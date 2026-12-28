#!/usr/bin/env python3
"""
Lightweight, zero-dependency HTML/PDF/text extraction, noise filtering,
anchor-to-end slicing, and English/Ethiopic sentence-aware chunking.
"""

from html.parser import HTMLParser
import json
import os
import re
import stat
import subprocess
import sys
import time
import urllib.parse
import urllib.request

_LIB_DIR = os.path.dirname(os.path.abspath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

try:
    import mode_manager
except ImportError:
    mode_manager = None

NOISE_TAGS = frozenset({
    "script", "style", "noscript", "svg", "canvas", "iframe", "object", "embed",
    "form", "nav", "aside", "footer", "header", "button", "select", "option",
    "optgroup", "textarea", "menu", "menuitem", "dialog", "template",
})

NOISE_ROLES = frozenset({
    "navigation", "banner", "contentinfo", "complementary", "search",
    "dialog", "alertdialog", "menu", "menubar", "toolbar", "advertisement",
})

SEMANTIC_CONTAINERS = frozenset({"article", "main"})
BLOCK_CONTAINERS = frozenset({"article", "main", "section", "div", "body"})
TEXT_BLOCK_TAGS = frozenset({
    "p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "pre", "dd", "dt", "figcaption",
})
VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})

NOISE_TOKEN_RE = re.compile(
    r"(?:^|[\s_\-.])("
    r"sidebar|side-bar|rightrail|leftrail|rail|nav|navbar|navigation|menu|"
    r"footer|header|masthead|cookie|cookies|consent|gdpr|onetrust|"
    r"ad|ads|advert|advertisement|advertising|banner|sponsor|sponsored|promo|"
    r"popup|modal|overlay|newsletter|subscribe|subscription|signup|"
    r"social|share|sharing|follow|comment|comments|disqus|"
    r"breadcrumb|breadcrumbs|toc|table-of-contents|"
    r"related|recommended|trending|popular|more-stories|read-next|"
    r"about|about-author|author-bio|bio-box|widget|widgets|pagination|pager"
    r")(?:$|[\s_\-.])",
    re.IGNORECASE,
)

# Plain-text noise line patterns (for plain text or PDF cleanup)
PLAIN_NOISE_LINE_RE = re.compile(
    r"^("
    r"accept\s+(all\s+)?cookies?|manage\s+cookies?|cookie\s+(policy|settings|preferences)|"
    r"subscribe(\s+now|\s+to\s+our\s+newsletter)?|sign\s+up\s+for\s+our|"
    r"share\s+(on|this|via)|follow\s+us(\s+on)?|advertisement|sponsored\s+content|"
    r"privacy\s+policy|terms\s+of\s+(service|use)|all\s+rights\s+reserved|"
    r"skip\s+to\s+(main\s+)?content|back\s+to\s+top|"
    r"related\s+(articles?|posts?|stories|links)|about\s+the\s+author|"
    r"recommended\s+for\s+you|you\s+may\s+also\s+like|trending\s+now"
    r")\b",
    re.IGNORECASE,
)

# Trailing section headings where plain-text articles typically end
TRAILING_NOISE_HEADING_RE = re.compile(
    r"^(related\s+(articles?|posts?|stories|reading|links)|"
    r"about\s+(the\s+author|us|this\s+site)|"
    r"recommended(\s+reading|\s+for\s+you)?|"
    r"more\s+(from|stories)|comments?|leave\s+a\s+comment|"
    r"share\s+this\s+article|follow\s+us)\s*:?$",
    re.IGNORECASE,
)

ETHIOPIC_RE = re.compile(r"[\u1200-\u137F]")
COMPANION_CACHE = (
    mode_manager.get_page_cache_file()
    if mode_manager
    else os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "linux-reader-writer", "page.json")
)
COMPANION_URL = os.environ.get("LRW_COMPANION_URL", "http://127.0.0.1:47319/extract")
MAX_LOCAL_FILE_BYTES = 5 * 1024 * 1024   # 5 MB
MAX_COMPANION_BYTES = 2 * 1024 * 1024    # 2 MB


def is_amharic(text: str) -> bool:
    return bool(ETHIOPIC_RE.search(text or ""))


def _is_noise_attrs(attrs_dict: dict) -> bool:
    if "hidden" in attrs_dict:
        return True
    aria_hidden = (attrs_dict.get("aria-hidden") or "").strip().lower()
    if aria_hidden == "true":
        return True
    role = (attrs_dict.get("role") or "").strip().lower()
    if role in NOISE_ROLES:
        return True
    style = (attrs_dict.get("style") or "").replace(" ", "").lower()
    if "display:none" in style or "visibility:hidden" in style:
        return True
    for key in ("id", "class", "data-testid", "aria-label"):
        val = attrs_dict.get(key) or ""
        if val and NOISE_TOKEN_RE.search(val):
            return True
    return False


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


class _Node:
    __slots__ = ("tag", "role", "is_noise", "children", "text_parts")

    def __init__(self, tag: str, role: str = "", is_noise: bool = False):
        self.tag = tag
        self.role = role
        self.is_noise = is_noise
        self.children = []
        self.text_parts = []


class CleanHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("root")
        self.stack = [self.root]
        self.noise_depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attrs_dict = {k.lower(): (v if v is not None else "") for k, v in attrs}
        role = attrs_dict.get("role", "").strip().lower()
        is_noise = (tag in NOISE_TAGS) or _is_noise_attrs(attrs_dict)

        if tag in VOID_TAGS:
            if tag == "br" and self.noise_depth == 0:
                self.stack[-1].text_parts.append("\n")
            return

        node = _Node(tag, role=role, is_noise=is_noise)
        self.stack[-1].children.append(node)
        self.stack.append(node)
        if is_noise:
            self.noise_depth += 1

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in VOID_TAGS:
            return
        # Pop matching tag if present on stack
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                for popped in self.stack[i:]:
                    if popped.is_noise:
                        self.noise_depth = max(0, self.noise_depth - 1)
                del self.stack[i:]
                break

    def handle_data(self, data):
        if self.noise_depth > 0 or not data:
            return
        self.stack[-1].text_parts.append(data)


def _node_blocks(node: _Node):
    """Collect clean paragraph/block strings from a non-noise node."""
    blocks = []

    def walk(n: _Node, buf: list):
        if n.is_noise:
            return
        is_block = n.tag in TEXT_BLOCK_TAGS or n.tag in BLOCK_CONTAINERS
        if is_block and buf:
            txt = _normalize_ws("".join(buf))
            if txt:
                blocks.append(txt)
            buf.clear()

        if n.text_parts:
            buf.append("".join(n.text_parts))

        for child in n.children:
            if child.is_noise:
                continue
            if child.tag in TEXT_BLOCK_TAGS or child.tag in BLOCK_CONTAINERS:
                if buf:
                    txt = _normalize_ws("".join(buf))
                    if txt:
                        blocks.append(txt)
                    buf.clear()
                sub_buf = []
                walk(child, sub_buf)
                if sub_buf:
                    txt = _normalize_ws("".join(sub_buf))
                    if txt:
                        blocks.append(txt)
            else:
                walk(child, buf)

        if is_block and buf:
            txt = _normalize_ws("".join(buf))
            if txt:
                blocks.append(txt)
            buf.clear()

    top_buf = []
    walk(node, top_buf)
    if top_buf:
        txt = _normalize_ws("".join(top_buf))
        if txt:
            blocks.append(txt)

    return blocks


def _iter_containers(root: _Node):
    """Yield (node, depth) for block containers that aren't inside noise."""
    def walk(n: _Node, depth: int):
        if n.is_noise:
            return
        if n.tag in BLOCK_CONTAINERS or n.role in ("main", "article"):
            yield (n, depth)
        for child in n.children:
            yield from walk(child, depth + 1)

    yield from walk(root, 0)


def _find_anchor_offset(text: str, anchor: str):
    """
    Find starting character offset of anchor in text.
    Tries:
      1. Exact match
      2. Case-insensitive normalized whitespace match
      3. First-words prefix match (robust to minor selection/DOM formatting diffs)
    Returns int offset or None.
    """
    if not text or not anchor:
        return None
    clean_anchor = _normalize_ws(anchor)
    if not clean_anchor:
        return None

    # 1. Exact
    idx = text.find(clean_anchor)
    if idx != -1:
        return idx

    # 2. Case-insensitive
    lower_text = text.lower()
    lower_anchor = clean_anchor.lower()
    idx = lower_text.find(lower_anchor)
    if idx != -1:
        return idx

    # 3. Prefix words (use up to first 8 words, min 3 words if available)
    words = lower_anchor.split()
    if len(words) >= 3:
        for count in (min(len(words), 10), min(len(words), 6), 4, 3):
            if count > len(words):
                continue
            prefix = " ".join(words[:count])
            idx = lower_text.find(prefix)
            if idx != -1:
                return idx

    # 4. Short fuzzy regex on alphanumeric/Ethiopic tokens (handles punctuation diffs)
    tokens = re.findall(r"[\w\u1200-\u137F]+", lower_anchor)
    if len(tokens) >= 2:
        sample = tokens[: min(len(tokens), 6)]
        pattern = r"\W+".join(re.escape(t) for t in sample)
        m = re.search(pattern, lower_text)
        if m:
            return m.start()

    return None


def _strip_trailing_noise_blocks(blocks: list) -> list:
    out = []
    for i, b in enumerate(blocks):
        if i > 0 and TRAILING_NOISE_HEADING_RE.match(b.strip()):
            break
        if PLAIN_NOISE_LINE_RE.match(b.strip()) and len(b.strip()) < 90:
            continue
        out.append(b)
    return out


def extract_from_html(html: str, anchor: str = ""):
    """
    Parse HTML, strip noise elements/sidebars, choose the best main container
    (preferring <article>/<main> containing the anchor), and slice from anchor downward.
    Returns dict: {text, matched_anchor, source_container, noise_filtered: True}
    """
    parser = CleanHTMLParser()
    parser.feed(html or "")
    parser.close()

    candidates = []
    for node, depth in _iter_containers(parser.root):
        blocks = _strip_trailing_noise_blocks(_node_blocks(node))
        if not blocks:
            continue
        full_text = "\n\n".join(blocks)
        if len(full_text) < 20:
            continue
        is_semantic = (node.tag in SEMANTIC_CONTAINERS) or (node.role in ("main", "article"))
        offset = _find_anchor_offset(full_text, anchor) if anchor else None
        candidates.append({
            "node": node,
            "depth": depth,
            "is_semantic": is_semantic,
            "text": full_text,
            "offset": offset,
            "length": len(full_text),
            "tag": node.tag,
        })

    if not candidates:
        return {
            "text": _normalize_ws(anchor),
            "matched_anchor": False,
            "source_container": "none",
            "noise_filtered": True,
        }

    chosen = None
    matched = False

    if anchor:
        matching = [c for c in candidates if c["offset"] is not None]
        if matching:
            matched = True
            # Prefer semantic containers (<article>, <main>), then deeper/tighter container
            # (avoid picking <body> if a tighter <article> or content <div> exists).
            semantic_matches = [c for c in matching if c["is_semantic"]]
            pool = semantic_matches if semantic_matches else matching
            # Prefer deeper container that still has meaningful remaining text after anchor
            meaningful = [c for c in pool if (c["length"] - c["offset"]) >= max(len(anchor), 40)]
            if meaningful:
                pool = meaningful
            chosen = max(pool, key=lambda c: (c["is_semantic"], c["depth"], -c["length"]))
            sliced = chosen["text"][chosen["offset"]:].strip()
            return {
                "text": sliced,
                "matched_anchor": True,
                "source_container": chosen["tag"],
                "noise_filtered": True,
            }

    # No anchor or anchor not matched: return best main container if no anchor was supplied
    if not anchor:
        semantic = [c for c in candidates if c["is_semantic"]]
        pool = semantic if semantic else candidates
        chosen = max(pool, key=lambda c: (c["is_semantic"], c["length"]))
        return {
            "text": chosen["text"],
            "matched_anchor": False,
            "source_container": chosen["tag"],
            "noise_filtered": True,
        }

    # Anchor supplied but not found in cleaned HTML -> fallback to anchor directly
    return {
        "text": _normalize_ws(anchor),
        "matched_anchor": False,
        "source_container": "fallback",
        "noise_filtered": True,
    }


def extract_from_plain_text(text: str, anchor: str = ""):
    """Clean plain text noise lines and slice from anchor downward."""
    if not text:
        return {
            "text": _normalize_ws(anchor),
            "matched_anchor": False,
            "source_container": "fallback",
            "noise_filtered": True,
        }

    # Normalize line endings and collapse PDF-style hyphenated wraps
    cleaned_lines = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            cleaned_lines.append("")
            continue
        # Drop standalone page numbers like "12" or "Page 3 of 10"
        if re.match(r"^(page\s+\d+(\s+of\s+\d+)?|\d{1,4})$", line, re.IGNORECASE):
            continue
        if PLAIN_NOISE_LINE_RE.match(line) and len(line) < 90:
            continue
        if TRAILING_NOISE_HEADING_RE.match(line) and cleaned_lines:
            break
        cleaned_lines.append(line)

    # Collapse multiple blank lines into paragraph breaks
    raw_joined = "\n".join(cleaned_lines)
    paragraphs = [
        _normalize_ws(re.sub(r"-\s*\n\s*", "", p))
        for p in re.split(r"\n{2,}", raw_joined)
    ]
    paragraphs = [p for p in paragraphs if p]
    full_text = "\n\n".join(paragraphs)

    if anchor:
        offset = _find_anchor_offset(full_text, anchor)
        if offset is not None:
            return {
                "text": full_text[offset:].strip(),
                "matched_anchor": True,
                "source_container": "text",
                "noise_filtered": True,
            }
        return {
            "text": _normalize_ws(anchor),
            "matched_anchor": False,
            "source_container": "fallback",
            "noise_filtered": True,
        }

    return {
        "text": full_text,
        "matched_anchor": False,
        "source_container": "text",
        "noise_filtered": True,
    }


def extract_from_pdf(pdf_path: str, anchor: str = ""):
    """Extract text from a local PDF using pdftotext and slice from anchor."""
    if not pdf_path or not os.path.isfile(pdf_path):
        return None
    try:
        st = os.lstat(pdf_path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 50 * 1024 * 1024:
            return None
        res = subprocess.run(
            ["pdftotext", "-nopgbrk", "--", pdf_path, "-"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        out = extract_from_plain_text(res.stdout, anchor=anchor)
        out["source_container"] = "pdf"
        return out
    except Exception:
        return None


def _try_companion_endpoint(anchor: str):
    """Optional one-shot HTTP fetch if a local loopback companion is listening."""
    try:
        parsed = urllib.parse.urlparse(COMPANION_URL)
        if parsed.scheme != "http" or (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
            return None
        req = urllib.request.Request(COMPANION_URL, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=0.35) as resp:
            raw = resp.read(MAX_COMPANION_BYTES + 1)
        if len(raw) > MAX_COMPANION_BYTES:
            return None
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        html = payload.get("html") or ""
        text = payload.get("text") or ""
        if html:
            res = extract_from_html(html, anchor=anchor)
            if res["matched_anchor"] or not anchor:
                res["source"] = "companion-html"
                return res
        if text:
            res = extract_from_plain_text(text, anchor=anchor)
            if res["matched_anchor"] or not anchor:
                res["source"] = "companion-text"
                return res
    except Exception:
        pass
    return None


def _try_companion_cache(anchor: str, max_age_sec: int = 300):
    """Read recent page snapshot written by the browser extension/native host."""
    if not os.path.isfile(COMPANION_CACHE) or os.path.islink(COMPANION_CACHE):
        return None
    try:
        st = os.lstat(COMPANION_CACHE)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > MAX_COMPANION_BYTES:
            return None
        if time.time() - st.st_mtime > max_age_sec:
            return None
        with open(COMPANION_CACHE, "r", encoding="utf-8", errors="replace") as f:
            payload = json.load(f)
        html = payload.get("html") or ""
        text = payload.get("text") or ""
        if html:
            res = extract_from_html(html, anchor=anchor)
            if res["matched_anchor"]:
                res["source"] = "extension-cache"
                return res
        if text:
            res = extract_from_plain_text(text, anchor=anchor)
            if res["matched_anchor"]:
                res["source"] = "extension-cache"
                return res
    except Exception:
        pass
    return None


def _path_from_uri(value: str):
    val = (value or "").strip()
    if val.startswith("file://"):
        parsed = urllib.parse.urlparse(val)
        return urllib.parse.unquote(parsed.path)
    return val


def resolve_reading_text(anchor: str = "", file_path: str = ""):
    """
    Resolve the clean text to read using:
      1. Explicit file_path (.html/.htm/.pdf/.txt)
      2. Companion HTTP endpoint (if running)
      3. Fresh extension cache ($XDG_RUNTIME_DIR/linux-reader-writer/page.json)
      4. file://*.pdf or local PDF path in anchor
      5. Fallback: selected anchor text directly
    """
    anchor = (anchor or "").strip()

    if file_path:
        path = _path_from_uri(file_path)
        ext = os.path.splitext(path)[1].lower()
        if ext == ".pdf":
            res = extract_from_pdf(path, anchor=anchor)
            if res:
                res["source"] = "pdf"
                return res
        elif os.path.isfile(path) and not os.path.islink(path):
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_LOCAL_FILE_BYTES:
                return {
                    "text": _normalize_ws(anchor),
                    "matched_anchor": False,
                    "source_container": "fallback",
                    "noise_filtered": False,
                    "source": "selection",
                }
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read(MAX_LOCAL_FILE_BYTES)
            if ext in (".html", ".htm", ".xhtml") or "<html" in content[:500].lower() or "<body" in content[:1000].lower():
                res = extract_from_html(content, anchor=anchor)
                res["source"] = "file-html"
                return res
            res = extract_from_plain_text(content, anchor=anchor)
            res["source"] = "file-text"
            return res

    # Try live companion if present (very short 0.35s timeout)
    norm_anchor = _normalize_ws(anchor)
    comp = _try_companion_endpoint(anchor)
    if comp and (comp["matched_anchor"] or not anchor):
        if not norm_anchor or len(_normalize_ws(comp.get("text", ""))) >= len(norm_anchor):
            return comp

    # Try recent extension cache only when it matches the user's anchor
    # Never let a cached/heuristic slice silently drop part of an explicit longer selection
    cache = _try_companion_cache(anchor)
    if cache and cache["matched_anchor"]:
        if not norm_anchor or len(_normalize_ws(cache.get("text", ""))) >= len(norm_anchor):
            return cache

    # Check if anchor itself is a PDF URI/path
    candidate_path = _path_from_uri(anchor)
    if candidate_path.lower().endswith(".pdf") and os.path.isfile(candidate_path):
        res = extract_from_pdf(candidate_path, anchor="")
        if res:
            res["source"] = "pdf"
            return res

    # Final fallback: read selected text directly
    return {
        "text": _normalize_ws(anchor),
        "matched_anchor": bool(anchor),
        "source_container": "selection",
        "noise_filtered": False,
        "source": "selection",
    }


# Sentence splitter supporting English (. ? !) and Ethiopic (። ፡ ? ! ፤)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?።፤\n])\s+|(?<=፡፡)\s*")


def chunk_text(text: str, min_len: int = 120, target_len: int = 300, max_len: int = 350):
    """
    Split text into ~250-350 character chunks along English and Ethiopic
    sentence boundaries (።, ፡, ?, !, ., ፤).
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return []

    # Normalize paragraph newlines to single spaces around sentence breaks
    paragraphs = [_normalize_ws(p) for p in re.split(r"\n{2,}", cleaned) if _normalize_ws(p)]
    units = []
    for para in paragraphs:
        parts = [p.strip() for p in _SENTENCE_SPLIT_RE.split(para) if p.strip()]
        units.extend(parts)

    # Break any single oversized sentence on Ethiopic ፡ / commas / spaces
    expanded = []
    for unit in units:
        if len(unit) <= max_len:
            expanded.append(unit)
            continue
        # Try clause boundary split first
        sub_parts = re.split(r"(?<=[,;:፣፡—])\s+", unit)
        buf = ""
        for sp in sub_parts:
            sp = sp.strip()
            if not sp:
                continue
            if len(sp) > max_len:
                # Hard word-boundary split
                words = sp.split()
                for w in words:
                    if not buf:
                        buf = w
                    elif len(buf) + 1 + len(w) <= max_len:
                        buf += " " + w
                    else:
                        expanded.append(buf)
                        buf = w
            elif not buf:
                buf = sp
            elif len(buf) + 1 + len(sp) <= target_len:
                buf += " " + sp
            else:
                expanded.append(buf)
                buf = sp
        if buf:
            expanded.append(buf)

    # Greedily pack units into ~250-350 char chunks
    chunks = []
    current = ""
    for u in expanded:
        if not current:
            current = u
        elif len(current) + 1 + len(u) <= max_len:
            current += " " + u
        else:
            chunks.append(current)
            current = u
    if current:
        chunks.append(current)

    # Merge a tiny trailing chunk into the previous one if it stays reasonable
    if len(chunks) >= 2 and len(chunks[-1]) < 60 and (len(chunks[-2]) + 1 + len(chunks[-1])) <= max_len + 60:
        chunks[-2] = chunks[-2] + " " + chunks[-1]
        chunks.pop()

    return chunks


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Extract, clean, slice, and chunk text for smart-read.")
    ap.add_argument("--file", default="", help="Path to HTML, PDF, or text file")
    ap.add_argument("--anchor", default="", help="Selected anchor text")
    ap.add_argument("--chunks", action="store_true", help="Include chunk list in JSON output")
    args = ap.parse_args()

    result = resolve_reading_text(anchor=args.anchor, file_path=args.file)
    result["lang"] = "am" if is_amharic(result["text"]) else "en"
    if args.chunks:
        result["chunks"] = chunk_text(result["text"])
        result["chunk_count"] = len(result["chunks"])
    print(json.dumps(result, ensure_ascii=False, indent=2))
