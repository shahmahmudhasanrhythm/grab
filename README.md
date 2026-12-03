<p align="center"><img src="docs/card.svg" alt="grab" width="100%"></p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.9%2B-3776AB?logo=python&logoColor=white" alt="Python 3.9+">
  <img src="https://img.shields.io/badge/dependencies-none-a78bfa" alt="no dependencies">
  <img src="https://img.shields.io/badge/single%20file-grab.py-101a33" alt="single file">
  <img src="https://img.shields.io/badge/license-MIT-5eead4" alt="MIT license">
</p>

A bulk downloader in a single file. You only need Python 3.9+ (no packages to install).

You give it a web page. It follows the page's links within the same site, as many levels deep as you allow, collects every file that matches your filter, and downloads them in parallel.

## Quick start

```bash
# 1. Preview what it would download (always do this first)
python grab.py https://example.com/resources/ --ext pdf --depth 2 --dry-run

# 2. Download
python grab.py https://example.com/resources/ --ext pdf --depth 2 --out pdfs
```

If the preview finds nothing, it lists the file types that are linked on the pages (for example `.pdf (120), .zip (4)`), so you can see what to ask for.

## Filters

| Option | What it does | Example |
|---|---|---|
| `--ext` | file types to download | `--ext pdf zip mp3` |
| `--match` | only file URLs matching a regex | `--match "_(qp\|ms)_"` keeps question papers and mark schemes |
| `--depth` | how many links deep to follow (default 1) | `--depth 3` |
| `--follow` | only follow page links matching a regex | `--follow "/physics/"` |
| `--exclude` | ignore URLs matching a regex | `--exclude "(login\|cart)"` |
| `--allow-domain` | let the crawl enter another domain | `--allow-domain files.example.com` |
| `--max-size` | skip files over N MB | `--max-size 50` |
| `--max-pages` | crawl limit (default 2000) | |

## Many start pages at once

Put one URL per line in a text file. Lines starting with `#` are ignored.

```bash
python grab.py --urls-file pages.txt --ext pdf --depth 1 --out downloads
```

To keep each start page's files apart, add a folder name after the URL. Files from that page then go into `downloads/<folder>/`:

```
https://example.com/physics/papers/  physics
https://example.com/chemistry/papers/  chemistry
```

## Speed and politeness

- `--workers 4` runs 4 downloads at once (maximum 16).
- `--delay 0.5` waits 0.5 s between requests to the same site. Different sites run in parallel, so lots of sites in one run is fast.
- It follows each site's `robots.txt` and its crawl-delay, backs off when the server says it's busy (429/503), and retries failed requests.

## Safe to re-run

- Press Ctrl+C at any time. Running the same command again skips finished files, resumes half-downloaded ones where the server allows it, and retries failures.
- Files with the same content are saved only once.
- Two different files with the same name both get saved: the second one gets a short code added to its name.
- `manifest.jsonl` in the output folder records each URL with its file, size, SHA-256 and status (`ok`, `duplicate`, `failed`, `robots`, `too_big`).
- `--keep-structure` copies the site's folder layout instead of saving everything in one flat folder.

## Limits

- It reads links from plain HTML. If a site builds its links with JavaScript, or puts files behind a login, the preview shows nothing found; that kind of site needs a browser-based tool.
- Check that you're allowed to download and use what you collect. A site's terms of use apply even when robots.txt permits crawling.

## License

MIT. See [LICENSE](LICENSE).
