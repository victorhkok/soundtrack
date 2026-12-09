"""Kugou search fix + lite-identity VIP check (Soundtrack v5.0).

1. Search URL must use the mobile endpoint (the old songsearch endpoint
   returns empty lists from overseas egress).
2. The raw mobile search endpoint must return items (this is the search
   fix itself — independent of playback).
3. Official /v5/url with NO user cookies (lite app identity only,
   IS_LITE=True) must answer errcode 20028 ("needs verification") for
   every quality — proving a logged-in token is REQUIRED, i.e. the lite
   identity alone cannot get VIP quality for free.
4. End-to-end parsed search returns 0 playable songs without a token
   (expected: third-party resolvers are unreachable from this egress and
   the official API refuses without a token).

Run from the repo root after: pip install -r requirements.txt and
pip install --no-deps -e ./repo (venv under ~/workspace, not /tmp).
No real credentials are used anywhere in this test.
"""

import sys

sys.path.insert(0, ".")

from musicdl.modules.sources.kugou import KugouMusicClient
from musicdl.modules.utils.kugouutils import KugouMusicClientUtils

PASS = []


def check(name, ok, detail=""):
    PASS.append(ok)
    print(("PASS " if ok else "FAIL ") + name + (f" — {detail}" if detail else ""))


def main():
    c = KugouMusicClient()
    # 1. search URL uses the mobile endpoint
    urls = c._constructsearchurls(keyword="稻香 周杰伦", rule={}, request_overrides={})
    url0 = urls[0] if isinstance(urls[0], str) else urls[0].get("url", "")
    check("search URL uses mobile endpoint",
          bool(urls) and "mobilecdn.kugou.com/api/v3/search/song" in url0,
          url0[:120])
    # 2. raw mobile search endpoint returns items
    raw = c.get(url0, verify=False)
    data = (raw.json() or {}).get("data", {}) if raw is not None else {}
    items = data.get("info", []) or []
    check("mobile search endpoint returns items",
          len(items) > 0, f"total={data.get('total')} info={len(items)}")
    if not items:
        print("cannot continue without a song hash")
        return 1
    file_hash = items[0].get("hash")
    print(f"first item: {items[0].get('songname')} | "
          f"{items[0].get('singername')} | hash={file_hash}")
    # 3. official /v5/url with NO cookies must answer errcode 20028
    # (the token gate). NOTE: pass cookies={} (not None) — sendrequest
    # does dict(cookies) and would raise TypeError on None; the client
    # itself defaults to {}.
    for q in ("viper_clear", "flac", "320", "128"):
        try:
            r = KugouMusicClientUtils.getsongurl(
                c.session, hash_value=file_hash, quality=q, cookies={})
            err = r.get("errcode") if isinstance(r, dict) else None
            check(f"official /v5/url quality={q} refuses without token (20028)",
                  err == 20028, f"errcode={err} status={r.get('status') if isinstance(r, dict) else type(r)}")
        except Exception as e:  # noqa: BLE001 - report, don't crash the test
            check(f"official /v5/url quality={q} refuses without token (20028)",
                  False, f"{type(e).__name__}: {e}")
    # 4. end-to-end parsed search yields 0 playable songs without a token
    res = c.search("稻香 周杰伦")
    check("parsed search yields 0 playable songs without token (expected)",
          len(res) == 0, f"n={len(res)}")
    print(f"\n{sum(PASS)}/{len(PASS)} checks passed")
    return 0 if all(PASS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
