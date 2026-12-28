#!/usr/bin/env python3
import argparse
import asyncio
import csv
import json
import re
import sys

import httpx
from playwright.async_api import async_playwright

URL = ("https://marketapp.org/rent/?tab=market&sort_by=price_per_day_desc&subtab=usernames&view=list"
       "&subtab=usernames&view=list")

USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
AT_RE = re.compile(r"(?<![\w@])@([A-Za-z][A-Za-z0-9_]{3,31})\b")
FRAGMENT_URL = "https://fragment.com/username/{}"
BOT_MARK = re.compile(r"can\s+be\s+used\s+for\s+bots", re.I)



class OrderedSet:
    def __init__(self):
        self.d = {}

    def add(self, x):
        self.d.setdefault(x, None)

    def __len__(self):
        return len(self.d)

    def __iter__(self):
        return iter(self.d)


def walk_json(obj, found):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and "username" in k.lower():
                v = v.lstrip("@")
                if USERNAME_RE.match(v):
                    found.add(v.lower())
            else:
                walk_json(v, found)
    elif isinstance(obj, list):
        for i in obj:
            walk_json(i, found)


async def collect_usernames(max_scrolls: int, limit: int, debug: bool) -> list[str]:
    found = OrderedSet()

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=not debug)
        ctx = await browser.new_context(
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
            viewport={"width": 1400, "height": 900},
        )
        page = await ctx.new_page()

        async def on_response(resp):
            try:
                if "json" not in (resp.headers.get("content-type") or ""):
                    return
                data = await resp.json()
            except Exception:
                return
            before = len(found)
            walk_json(data, found)
            if debug and len(found) > before:
                print(f"[api] {resp.url} -> +{len(found) - before}", file=sys.stderr)

        page.on("response", lambda r: asyncio.create_task(on_response(r)))

        await page.goto(URL, wait_until="networkidle", timeout=60000)
        await page.wait_for_timeout(2000)

        async def dom_scan():
            text = await page.evaluate("document.body.innerText")
            for m in AT_RE.findall(text):
                found.add(m.lower())
            hrefs = await page.evaluate(
                "Array.from(document.querySelectorAll('a')).map(a => a.href)")
            for h in hrefs:
                m = re.search(r"(?:t\.me/|fragment\.com/username/|[?&]username=)"
                              r"([A-Za-z][A-Za-z0-9_]{3,31})", h)
                if m:
                    found.add(m.group(1).lower())

        stale = 0
        for i in range(max_scrolls):
            n0 = len(found)
            await dom_scan()
            await page.mouse.wheel(0, 4000)
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await page.wait_for_timeout(1200)

            for label in ("Load more", "Show more", "Ещё", "Показать ещё"):
                btn = page.get_by_text(label, exact=False).first
                try:
                    if await btn.is_visible(timeout=200):
                        await btn.click()
                        await page.wait_for_timeout(1000)
                except Exception:
                    pass

            stale = stale + 1 if len(found) == n0 else 0
            print(f"scroll {i + 1}: {len(found)} usernames", file=sys.stderr)
            if len(found) >= limit or stale >= 4:
                break

        await dom_scan()
        await browser.close()

    return list(found)[:limit]



async def check_fragment(client: httpx.AsyncClient, name: str, sem, retries=3):
    async with sem:
        for attempt in range(retries):
            try:
                r = await client.get(FRAGMENT_URL.format(name))
                if r.status_code == 429:
                    await asyncio.sleep(3 * (attempt + 1))
                    continue
                if r.status_code != 200:
                    return name, "http_%d" % r.status_code
                return name, "yes" if BOT_MARK.search(r.text) else "no"
            except httpx.HTTPError:
                await asyncio.sleep(1.5 * (attempt + 1))
        return name, "error"


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=800,
                    help="сколько юзернеймов собрать")
    ap.add_argument("--max-scrolls", type=int, default=300)
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--out", default="result.csv")
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--only-bots", action="store_true",
                    help="в CSV писать только юзы с пометкой для ботов")
    args = ap.parse_args()

    names = await collect_usernames(args.max_scrolls, args.limit, args.debug)
    print(f"Собрано юзернеймов: {len(names)}", file=sys.stderr)
    if not names:
        print("Ничего не найдено — запусти с --debug и посмотри, что грузит страница.",
              file=sys.stderr)
        return

    sem = asyncio.Semaphore(args.concurrency)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                             "AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
               "Accept-Language": "en-US,en;q=0.9"}
    order = {n: i for i, n in enumerate(names)}
    results = []
    hits = 0

    with open(args.out, "w", newline="", encoding="utf-8") as f, \
            open("hits.txt", "w", encoding="utf-8") as hf:
        w = csv.writer(f)
        w.writerow(["username", "can_be_used_for_bots", "fragment_url"])

        print(f"\nПроверяю на Fragment (найденные выводятся сразу):\n", flush=True)

        async with httpx.AsyncClient(headers=headers, timeout=20,
                                     follow_redirects=True) as client:
            tasks = [check_fragment(client, n, sem) for n in names]
            for i, fut in enumerate(asyncio.as_completed(tasks), 1):
                n, st = await fut
                results.append((n, st))

                if st == "yes":
                    hits += 1
                    print(f"[{i}/{len(names)}] НАЙДЕН: @{n}  "
                          f"{FRAGMENT_URL.format(n)}", flush=True)
                    hf.write(f"@{n}\n")
                    hf.flush()
                elif i % 50 == 0:
                    print(f"[{i}/{len(names)}] проверено, найдено: {hits}",
                          flush=True)

                if not args.only_bots or st == "yes":
                    w.writerow([n, st, FRAGMENT_URL.format(n)])
                    f.flush()
                await asyncio.sleep(0.2)

    results.sort(key=lambda r: order[r[0]])
    if args.only_bots:
        results = [r for r in results if r[1] == "yes"]
    with open(args.out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["username", "can_be_used_for_bots", "fragment_url"])
        for n, st in results:
            w.writerow([n, st, FRAGMENT_URL.format(n)])

    print(f"\nГотово. С пометкой для ботов: {hits}")
    print(f"Все результаты: {args.out}, только найденные: hits.txt")


if __name__ == "__main__":
    asyncio.run(main())
