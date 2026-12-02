#!/usr/bin/env python3
"""grab.py — a polite bulk downloader. Python 3.9+, standard library only.

Give it one or more web pages. It follows links on the same site (as deep as you allow),
picks out the files you want by extension or pattern, and downloads them in parallel.

  python grab.py URL [URL ...] --ext pdf --depth 2 --out downloads
  python grab.py --urls-file pages.txt --match "_(qp|ms)_" --dry-run

Features: parallel downloads, per-site rate limiting, retries with backoff, resume of
half-finished files, skips files you already have, removes duplicate files by content,
keeps original file names, and writes a manifest of everything downloaded.
It follows each site's robots.txt rules.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse as up
import urllib.request as ur
import urllib.robotparser as rp
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path

UA = "grab.py/1.0 (+personal bulk downloader)"
STOP = threading.Event()


# ------------------------------------------------------------------ HTML links

class _Links(HTMLParser):
    ATTRS = {"a": "href", "iframe": "src", "embed": "src", "source": "src", "link": "href", "object": "data"}

    def __init__(self, base: str):
        super().__init__()
        self.base, self.links = base, []

    def handle_starttag(self, tag, attrs):
        if tag == "base":
            href = dict(attrs).get("href")
            if href:
                self.base = up.urljoin(self.base, href)
        want = self.ATTRS.get(tag)
        if want:
            v = dict(attrs).get(want)
            if v and not v.startswith(("javascript:", "mailto:", "#", "data:")):
                self.links.append(up.urldefrag(up.urljoin(self.base, v.strip()))[0])


def extract_links(html: str, base: str) -> list[str]:
    p = _Links(base)
    try:
        p.feed(html)
    except Exception:
        pass
    return list(dict.fromkeys(p.links))


# ------------------------------------------------------------------ politeness

class Polite:
    """robots.txt rules and a minimum gap between requests to the same host."""

    def __init__(self, delay: float):
        self.delay = delay
        self.robots: dict[str, rp.RobotFileParser | None] = {}
        self.next_ok: dict[str, float] = {}
        self.lock = threading.Lock()

    def _robots(self, url: str) -> rp.RobotFileParser | None:
        u = up.urlsplit(url)
        root = f"{u.scheme}://{u.netloc}"
        with self.lock:
            if root in self.robots:
                return self.robots[root]
        r = rp.RobotFileParser()
        try:
            req = ur.Request(root + "/robots.txt", headers={"User-Agent": UA})
            with ur.urlopen(req, timeout=15) as resp:
                r.parse(resp.read().decode("utf-8", "replace").splitlines())
        except urllib.error.HTTPError as e:
            r = None if e.code in (401, 403) else _allow_all()
            if r is None:          # robots.txt itself forbidden: treat the site as off-limits
                r = _deny_all()
        except Exception:
            r = _allow_all()
        with self.lock:
            self.robots[root] = r
        return r

    def allowed(self, url: str) -> bool:
        r = self._robots(url)
        return r.can_fetch(UA, url) if r else True

    def wait(self, url: str) -> None:
        host = up.urlsplit(url).netloc
        r = self._robots(url)
        gap = max(self.delay, (r.crawl_delay(UA) or 0) if r else 0)
        with self.lock:
            now = time.monotonic()
            t = max(now, self.next_ok.get(host, 0))
            self.next_ok[host] = t + gap
        if t > now:
            time.sleep(t - now)


def _allow_all():
    r = rp.RobotFileParser()
    r.parse([])
    return r


def _deny_all():
    r = rp.RobotFileParser()
    r.parse(["User-agent: *", "Disallow: /"])
    return r


# ------------------------------------------------------------------ HTTP

def request(url: str, polite: Polite, headers: dict | None = None, method: str = "GET",
            retries: int = 4, timeout: int = 60):
    """Open a URL with rate limiting and retries. Returns the response (caller closes)."""
    h = {"User-Agent": UA, **(headers or {})}
    for attempt in range(retries + 1):
        if STOP.is_set():
            raise KeyboardInterrupt
        polite.wait(url)
        try:
            return ur.urlopen(ur.Request(url, headers=h, method=method), timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                ra = e.headers.get("Retry-After")
                time.sleep(float(ra) if ra and ra.isdigit() else 2 ** attempt)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt < retries:
                time.sleep(2 ** attempt)
                continue
            raise


# ------------------------------------------------------------------ crawl

def is_wanted(url: str, exts: set[str], match: re.Pattern | None) -> bool:
    path = up.unquote(up.urlsplit(url).path).lower()
    if match and not match.search(url):
        return False
    if exts:
        return any(path.endswith("." + e) for e in exts)
    return bool(match)


def crawl(starts: list[str], args, polite: Polite, log) -> tuple[list[str], Counter]:
    exts = {e.lower().lstrip(".") for e in args.ext}
    match = re.compile(args.match, re.I) if args.match else None
    follow = re.compile(args.follow, re.I) if args.follow else None
    exclude = re.compile(args.exclude, re.I) if args.exclude else None
    hosts = {up.urlsplit(s).netloc for s in starts} | set(args.allow_domain)

    files: dict[str, None] = {}
    ext_seen: Counter = Counter()
    seen: set[str] = set()
    frontier = []
    for s in starts:
        if is_wanted(s, exts, match):
            files[s] = None
        else:
            frontier.append(s)

    def visit(url: str) -> list[str]:
        if not polite.allowed(url):
            log(f"  robots.txt disallows {url}")
            return []
        try:
            with request(url, polite) as resp:
                ctype = resp.headers.get("Content-Type", "")
                if "html" not in ctype:
                    return []
                body = resp.read(20_000_000).decode(resp.headers.get_content_charset() or "utf-8", "replace")
                return extract_links(body, resp.geturl())
        except KeyboardInterrupt:
            raise
        except Exception as e:
            log(f"  ! page failed {url}: {e}")
            return []

    depth = 0
    with cf.ThreadPoolExecutor(args.workers) as pool:
        while frontier and not STOP.is_set():
            batch = [u for u in frontier if u not in seen]
            seen.update(batch)
            if len(seen) > args.max_pages:
                log(f"  reached --max-pages {args.max_pages}; stopping the crawl")
                batch = batch[: max(0, args.max_pages - (len(seen) - len(batch)))]
            log(f"depth {depth}: reading {len(batch)} page(s)")
            nxt: list[str] = []
            for links in pool.map(visit, batch):
                for l in links:
                    if not l.startswith(("http://", "https://")) or (exclude and exclude.search(l)):
                        continue
                    ext = Path(up.urlsplit(l).path).suffix.lower().lstrip(".")
                    if ext:
                        ext_seen[ext] += 1
                    if is_wanted(l, exts, match):
                        files[l] = None
                    elif depth < args.depth and up.urlsplit(l).netloc in hosts and l not in seen \
                            and (not follow or follow.search(l)) and ext in ("", "html", "htm", "php", "asp", "aspx", "jsp"):
                        nxt.append(l)
            frontier = list(dict.fromkeys(nxt))
            depth += 1
            if len(seen) >= args.max_pages:
                break
    return list(files), ext_seen


# ------------------------------------------------------------------ download

class Manifest:
    def __init__(self, path: Path):
        self.path, self.lock = path, threading.Lock()
        self.by_url: dict[str, dict] = {}
        self.by_hash: dict[str, str] = {}
        self.owner: dict[str, str] = {}     # file path -> URL that owns it
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                self.by_url[r["url"]] = r
                if r.get("file") and r.get("status") == "ok":
                    self.owner.setdefault(r["file"], r["url"])
                if r.get("sha256") and r.get("status") == "ok":
                    self.by_hash.setdefault(r["sha256"], r["file"])

    def add(self, rec: dict) -> None:
        with self.lock:
            self.by_url[rec["url"]] = rec
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")


def _filename(url: str, resp) -> str:
    cd = resp.headers.get("Content-Disposition", "") if resp else ""
    m = re.search(r"filename\*=UTF-8''([^;]+)", cd) or re.search(r'filename="?([^";]+)"?', cd)
    name = up.unquote(m.group(1)) if m else up.unquote(Path(up.urlsplit(url).path).name)
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .") or "download"
    return name[:200]


def target_path(url: str, out: Path, structure: bool, name: str) -> Path:
    if structure:
        u = up.urlsplit(url)
        parts = [p for p in up.unquote(u.path).split("/")[:-1] if p not in ("", ".", "..")]
        return out.joinpath(re.sub(r"[^\w.-]", "_", u.netloc), *parts, name)
    return out / name


def download(url: str, args, polite: Polite, man: Manifest, log, out: Path) -> str:
    if STOP.is_set():
        return "stopped"
    prev = man.by_url.get(url)
    if prev and prev.get("status") in ("ok", "duplicate") and Path(prev["file"]).exists():
        return "have"
    if not polite.allowed(url):
        man.add({"url": url, "status": "robots"})
        return "robots"
    try:
        # find name and size first so finished files are skipped without re-downloading
        try:
            with request(url, polite, method="HEAD", retries=1, timeout=30) as h:
                name, size = _filename(url, h), int(h.headers.get("Content-Length") or 0)
        except Exception:
            name, size = _filename(url, None), 0
        dest = target_path(url, out, args.keep_structure, name)
        with man.lock:   # two URLs with the same file name must not write to the same path
            owner = man.owner.get(str(dest))
            if owner not in (None, url):
                dest = dest.with_name(f"{dest.stem}_{hashlib.md5(url.encode()).hexdigest()[:6]}{dest.suffix}")
            man.owner[str(dest)] = url
        if dest.exists() and (size == 0 or dest.stat().st_size == size):
            man.add({"url": url, "file": str(dest), "status": "ok", "bytes": dest.stat().st_size,
                     "sha256": _sha(dest)})
            return "have"
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        start = part.stat().st_size if part.exists() else 0
        headers = {"Range": f"bytes={start}-"} if start else {}
        with request(url, polite, headers=headers) as resp:
            mode = "ab" if start and resp.status == 206 else "wb"
            if args.max_size and int(resp.headers.get("Content-Length") or 0) > args.max_size * 1_048_576:
                man.add({"url": url, "status": "too_big"})
                return "too_big"
            with part.open(mode) as f:
                while chunk := resp.read(1 << 16):
                    if STOP.is_set():
                        raise KeyboardInterrupt
                    f.write(chunk)
        part.replace(dest)
        digest = _sha(dest)
        with man.lock:
            first = man.by_hash.get(digest)
            if first is None:
                man.by_hash[digest] = str(dest)
        if first and first != str(dest) and Path(first).exists():
            dest.unlink()
            man.add({"url": url, "file": first, "status": "duplicate", "sha256": digest})
            return "duplicate"
        man.add({"url": url, "file": str(dest), "status": "ok", "bytes": dest.stat().st_size, "sha256": digest})
        log(f"  + {dest.name} ({dest.stat().st_size // 1024} KB)")
        return "ok"
    except KeyboardInterrupt:
        return "stopped"
    except Exception as e:
        man.add({"url": url, "status": "failed", "error": str(e)[:200]})
        log(f"  ! {url}: {e}")
        return "failed"


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


# ------------------------------------------------------------------ main

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("urls", nargs="*", help="start pages (or direct file links)")
    ap.add_argument("--urls-file", help="text file: one URL per line, optionally followed by a subfolder name")
    ap.add_argument("--ext", nargs="*", default=[], help="file types to download, e.g. pdf zip mp3")
    ap.add_argument("--match", help="only download URLs matching this regex, e.g. '_(qp|ms)_'")
    ap.add_argument("--depth", type=int, default=1, help="how many links deep to follow (default 1)")
    ap.add_argument("--follow", help="only follow page links matching this regex")
    ap.add_argument("--exclude", help="ignore any URL matching this regex")
    ap.add_argument("--allow-domain", nargs="*", default=[], help="extra domains the crawl may enter")
    ap.add_argument("--out", default="downloads", help="output folder (default downloads)")
    ap.add_argument("--keep-structure", action="store_true", help="mirror the site's folders instead of one flat folder")
    ap.add_argument("--workers", type=int, default=4, help="parallel connections (default 4)")
    ap.add_argument("--delay", type=float, default=0.5, help="seconds between requests to one site (default 0.5)")
    ap.add_argument("--max-pages", type=int, default=2000, help="stop crawling after this many pages")
    ap.add_argument("--max-size", type=float, default=0, help="skip files bigger than this many MB")
    ap.add_argument("--dry-run", action="store_true", help="list what would be downloaded, download nothing")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    # each start page can name its own subfolder: "URL  folder" in --urls-file
    jobs: dict[str, list[str]] = {"": list(args.urls)}
    if args.urls_file:
        for line in Path(args.urls_file).read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            url, _, sub = line.partition(" ")
            sub = re.sub(r'[<>:"/\\|?*]', "_", sub.strip())
            jobs.setdefault(sub, []).append(url.strip())
    jobs = {k: v for k, v in jobs.items() if v}
    if not jobs:
        ap.error("give at least one URL or --urls-file")
    if not args.ext and not args.match:
        ap.error("say what to download with --ext (e.g. --ext pdf) and/or --match REGEX")
    args.workers = max(1, min(args.workers, 16))
    args.delay = max(args.delay, 0.1)

    log = (lambda *a: None) if args.quiet else (lambda *a: print(*a, flush=True))
    signal.signal(signal.SIGINT, lambda *_: (STOP.set(), print("\nstopping... (run again to resume)")))
    polite = Polite(args.delay)

    t0 = time.time()
    total: Counter = Counter()
    for sub, starts in jobs.items():
        if STOP.is_set():
            break
        out = Path(args.out) / sub if sub else Path(args.out)
        if sub:
            log(f"\n== {sub}")
        total += run_job(starts, out, args, polite, log)
    if not args.dry_run:
        print(f"\nall done in {time.time() - t0:.0f}s: "
              + ", ".join(f"{k} {v}" for k, v in total.most_common()) + f"  -> {Path(args.out).resolve()}")
        if total["failed"]:
            print("failed files are listed in manifest.jsonl; run the same command again to retry them")
    return 1 if total["failed"] else 0


def run_job(starts: list[str], out: Path, args, polite: Polite, log) -> Counter:
    files, ext_seen = crawl(starts, args, polite, log)
    log(f"found {len(files)} file(s) to download")
    if ext_seen and not files:
        log("file types linked on the pages: " + ", ".join(f".{e} ({n})" for e, n in ext_seen.most_common(10)))
    out.mkdir(parents=True, exist_ok=True)
    results: Counter = Counter()
    if args.dry_run:
        (out / "planned.txt").write_text("\n".join(files) + "\n", encoding="utf-8")
        for f in files[:50]:
            print(" ", f)
        if len(files) > 50:
            print(f"  ... and {len(files) - 50} more (full list in {out/'planned.txt'})")
        return results
    man = Manifest(out / "manifest.jsonl")
    with cf.ThreadPoolExecutor(args.workers) as pool:
        futs = [pool.submit(download, u, args, polite, man, log, out) for u in files]
        for i, fut in enumerate(cf.as_completed(futs), 1):
            results[fut.result()] += 1
            if not args.quiet and i % 25 == 0:
                print(f"  progress {i}/{len(files)}", flush=True)
    log("  " + ", ".join(f"{k} {v}" for k, v in results.most_common()))
    return results


if __name__ == "__main__":
    sys.exit(main())
