#!/usr/bin/env python3
"""EAA quick scan: accessibility defects that show in the raw HTML of a page.

  python3 eaa_scan.py https://example.com
  python3 eaa_scan.py https://example.com https://example.com/cart --json

Standard library only (Python 3.8+). Checks a handful of WCAG 2.1 AA items that a
static read can see: html lang, image alt, form labels, button and link names,
pinch-zoom, <main>, skip link, heading jumps, duplicate ids. It is a quick scan of
the pages you give it, not a conformance audit: colour contrast, keyboard order,
touch-target size, captions and screen-reader flow need a browser or a person.
No score, no grade: each line is pass, warn, fail or info.
"""
import argparse
import gzip
import json
import re
import ssl
import sys
import urllib.error
import urllib.request
import zlib
from html.parser import HTMLParser

MAX_BYTES = 2_000_000
UA = "ai-search-skills/0.1 (+https://github.com/citedby-eu/ai-search-skills)"
BROWSER_UA = UA

# ---------------------------------------------------------------- fetching

class Resp:
    def __init__(self, url, status, headers, body, error=None):
        self.url, self.status, self.headers, self.body, self.error = url, status, headers, body, error

    @property
    def text(self):
        return self.body.decode("utf-8", "replace") if self.body else ""


def fetch(url, ua=UA, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "text/html,*/*;q=0.8",
                                               "Accept-Encoding": "gzip, deflate"})
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            raw = r.read(MAX_BYTES)
            enc = (r.headers.get("Content-Encoding") or "").lower()
            if enc == "gzip":
                raw = gzip.decompress(raw)
            elif enc == "deflate":
                raw = zlib.decompress(raw)
            return Resp(r.geturl(), r.status, dict(r.headers), raw)
    except urllib.error.HTTPError as e:
        try:
            body = e.read(MAX_BYTES)
        except Exception:
            body = b""
        return Resp(url, e.code, dict(e.headers or {}), body)
    except Exception as e:  # DNS, TLS, timeout
        return Resp(url, 0, {}, b"", error=str(e)[:160])


# ---------------------------------------------------------------- HTML parsing

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


class Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.lang = None
        self.title = ""
        self.meta = {}
        self.headings = []          # (level, text)
        self.imgs = []              # attrs dict
        self.links = []             # dict(text, attrs)
        self.buttons = []
        self.inputs = []            # attrs dict
        self.labels_for = set()
        self.label_wrap_inputs = 0
        self.jsonld = []
        self.words = 0
        self.first_p_words = None
        self.has_main = False
        self.has_nav = False
        self.has_h1 = 0
        self.scripts = 0
        self.root_empty = False
        self._stack = []
        self._buf = []
        self._skip = 0
        self._in_title = False
        self._cur = None            # current capture: ("h", level) / ("a", dict) / ("button", dict) / ("jsonld",) / ("p",)
        self._label_depth = 0
        self._text_since_h1 = []
        self._ids = {}

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "html":
            self.lang = a.get("lang")
        if tag in ("script", "style", "noscript", "template", "svg"):
            if tag == "script":
                self.scripts += 1
                if a.get("type", "").lower() == "application/ld+json":
                    self._cur = ("jsonld",)
                    self._buf = []
            self._skip += 1
            self._stack.append(tag)
            return
        if "id" in a:
            self._ids[a["id"]] = self._ids.get(a["id"], 0) + 1
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            k = (a.get("name") or a.get("property") or "").lower()
            if k:
                self.meta[k] = a.get("content", "")
        elif tag == "main" or a.get("role") == "main":
            self.has_main = True
        elif tag == "nav" or a.get("role") == "navigation":
            self.has_nav = True
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._cur = ("h", int(tag[1]))
            self._buf = []
            if tag == "h1":
                self.has_h1 += 1
        elif tag == "img":
            self.imgs.append(a)
            if self._cur and self._cur[0] in ("a", "button") and a.get("alt"):
                self._buf.append(" " + a["alt"] + " ")  # an img alt names its link or button
        elif tag == "a":
            self._cur = ("a", a)
            self._buf = []
        elif tag == "button":
            self._cur = ("button", a)
            self._buf = []
        elif tag == "label":
            self._label_depth += 1
            if a.get("for"):
                self.labels_for.add(a["for"])
        elif tag in ("input", "select", "textarea"):
            t = a.get("type", "text").lower()
            if t not in ("hidden", "submit", "button", "reset", "image"):
                a["_tag"] = tag
                a["_wrapped"] = "1" if self._label_depth else ""
                self.inputs.append(a)
        elif tag == "p" and self.first_p_words is None and self.has_h1:
            self._cur = ("p",)
            self._buf = []
        if tag not in VOID:
            self._stack.append(tag)

    def handle_endtag(self, tag):
        if self._stack and tag in self._stack:
            while self._stack:
                t = self._stack.pop()
                if t in ("script", "style", "noscript", "template", "svg"):
                    self._skip -= 1
                if t == tag:
                    break
        if tag == "script" and self._cur and self._cur[0] == "jsonld":
            self.jsonld.append("".join(self._buf))
            self._cur = None
        if tag == "title":
            self._in_title = False
        elif tag == "label" and self._label_depth:
            self._label_depth -= 1
        elif self._cur and self._cur[0] == "h" and tag == "h%d" % self._cur[1]:
            self.headings.append((self._cur[1], " ".join("".join(self._buf).split())))
            self._cur = None
        elif self._cur and self._cur[0] == "a" and tag == "a":
            self.links.append({"text": " ".join("".join(self._buf).split()), "attrs": self._cur[1]})
            self._cur = None
        elif self._cur and self._cur[0] == "button" and tag == "button":
            self.buttons.append({"text": " ".join("".join(self._buf).split()), "attrs": self._cur[1]})
            self._cur = None
        elif self._cur and self._cur[0] == "p" and tag == "p":
            n = len("".join(self._buf).split())
            if n >= 5:
                self.first_p_words = n
            self._cur = None

    def handle_data(self, data):
        if self._cur and self._cur[0] == "jsonld":
            self._buf.append(data)
            return
        if self._skip:
            return
        if self._in_title:
            self.title += data
        else:
            self.words += len(data.split())
        if self._cur:
            self._buf.append(data)

    def ids_duplicated(self):
        return [i for i, n in self._ids.items() if n > 1]



# ---------------------------------------------------------------- checks

def scan(page):
    """Return a list of (level, message, fix) for one parsed page."""
    out = []
    add = lambda lvl, msg, fix="": out.append((lvl, msg, fix))
    if not page.lang:
        add("fail", "<html> has no lang attribute (WCAG 3.1.1)", 'Add lang="en" (or your language).')
    else:
        add("pass", "<html lang=%r>" % page.lang)
    no_alt = [i for i in page.imgs if "alt" not in i and i.get("role") not in ("presentation", "none")]
    if no_alt:
        add("fail", "%d of %d images have no alt attribute (WCAG 1.1.1)" % (len(no_alt), len(page.imgs)),
            'Describe informative images; use alt="" for decorative ones.')
    elif page.imgs:
        add("pass", "All %d images have an alt attribute" % len(page.imgs))
    unl = [i for i in page.inputs
           if not (i.get("aria-label") or i.get("aria-labelledby") or i.get("title") or i.get("_wrapped")
                   or (i.get("id") and i["id"] in page.labels_for))]
    if unl:
        add("fail", "%d of %d form fields have no label (WCAG 1.3.1, 3.3.2). A placeholder is not a label" % (len(unl), len(page.inputs)),
            "Add <label for=id> or aria-label to every field.")
    elif page.inputs:
        add("pass", "All %d form fields have a label" % len(page.inputs))
    eb = [b for b in page.buttons if not b["text"] and not (b["attrs"].get("aria-label") or b["attrs"].get("aria-labelledby") or b["attrs"].get("title"))]
    if eb:
        add("fail", "%d button(s) with no accessible name (WCAG 4.1.2)" % len(eb), "Add text or aria-label.")
    ea = [l for l in page.links if l["attrs"].get("href") and not l["text"]
          and not (l["attrs"].get("aria-label") or l["attrs"].get("aria-labelledby") or l["attrs"].get("title"))]
    if ea:
        add("warn", "%d link(s) with no text (an img alt inside counts; icon-only links need aria-label) (WCAG 2.4.4)" % len(ea),
            "Give each icon link an aria-label.")
    vp = page.meta.get("viewport", "").replace(" ", "").lower()
    if "user-scalable=no" in vp or re.search(r"maximum-scale=1(\.0)?(,|$)", vp):
        add("fail", "Viewport blocks pinch-zoom (WCAG 1.4.4)", "Remove user-scalable=no and maximum-scale=1.")
    if page.has_main:
        add("pass", "<main> landmark present")
    else:
        add("warn", "No <main> landmark (WCAG 1.3.1, 2.4.1)", "Wrap the main content in <main>.")
    skip = any(l["attrs"].get("href", "").startswith("#") and re.search(r"skip|main|content|contenido|contenu|inhalt|inhoud", (l["text"] + l["attrs"].get("href", "")).lower())
               for l in page.links[:8])
    if skip:
        add("pass", "Skip link found")
    else:
        add("warn", "No skip-to-content link among the first links (WCAG 2.4.1)", 'Add <a href="#main">Skip to content</a> as the first link.')
    lv = [l for l, _ in page.headings]
    jumps = [(a, b) for a, b in zip(lv, lv[1:]) if b - a > 1]
    if jumps:
        add("warn", "Heading levels skip (e.g. H%d to H%d) (WCAG 1.3.1)" % jumps[0], "Do not skip levels.")
    dup = page.ids_duplicated()
    if dup:
        add("warn", "%d duplicate id value(s), e.g. %r (breaks label links)" % (len(dup), dup[0]), "Make ids unique.")
    add("info", "Not checked here (needs a browser or a person): colour contrast, keyboard focus order, touch-target size, captions, screen-reader flow")
    return out


def scan_url(url):
    r = fetch(url)
    if r.status == 0 or r.status >= 400:
        return [("fail", "Could not read %s: %s" % (url, r.status or r.error), "Check the address and that the page is public.")]
    p = Page()
    p.feed(r.text)
    return scan(p)


def main(argv=None):
    ap = argparse.ArgumentParser(description="EAA quick scan of raw HTML (WCAG 2.1 AA items a static read can see)")
    ap.add_argument("urls", nargs="+", help="page URLs of YOUR site, e.g. home, product, cart, contact")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    a = ap.parse_args(argv)
    results = {u: scan_url(u if re.match(r"^https?://", u) else "https://" + u) for u in a.urls}
    if a.json:
        print(json.dumps({u: [{"level": l, "message": m, "fix": f} for l, m, f in rows] for u, rows in results.items()}, indent=2))
    else:
        for u, rows in results.items():
            print("== " + u)
            for l, m, f in rows:
                print("[%s] %s" % (l.upper(), m))
                if f and l in ("warn", "fail"):
                    print("      Fix: " + f)
    return 1 if any(l == "fail" for rows in results.values() for l, _, _ in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
