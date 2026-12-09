"""Kugou search fix + lite-identity VIP check (Soundtrack v5.0).

1. Search URL must NOT carry platform=WebFilter (Kugou answers overseas
   requests with total 0 / empty lists when it is present).
2. KugouMusicClient.search must return results for a popular song.
3. Official /v5/url with NO user cookies (lite app identity only,
   IS_LITE=True) — report which qualities return a playable URL, to
   decide whether a 酷狗畅听版 token is even needed for VIP quality.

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
    # 1. search URL has no platform param
    urls = c._constructsearchurls(keyword="稻香 周杰伦", rule={}, request_overrides={})
    url0 = urls[0] if isinstance(urls[0], str) else urls[0].get("url", "")
    check("search URL has no platform param",
          bool(urls) and "platform=" not in url0, url0[:120])
    # 2. search returns results
    res = c.search("稻香 周杰伦")
    check("Kugou search returns results", len(res) > 0, f"n={len(res)}")
    if not res:
        print("cannot continue without a song hash")
        return 1
    s0 = res[0]
    print(f"first result: {s0.song_name} | {s0.singers} | {s0.file_size} | {s0.ext}")
    file_hash = getattr(s0, "identifier", None) or s0.raw_data.get("search", {}).get("hash")
    print("file hash:", file_hash)
    # 3. official /v5/url per quality, NO cookies (lite identity only)
    for q in ("viper_clear", "flac", "320", "128"):
        try:
            r = KugouMusicClientUtils.getsongurl(
                c.session, hash_value=file_hash, quality=q, cookies=None)
            url = ""
            if isinstance(r, dict):
                url = r.get("url") or r.get("backupUrl") or ""
                if isinstance(url, (list, tuple)):
                    url = url[0] if url else ""
            check(f"official /v5/url quality={q} returns URL (no cookies)",
                  isinstance(url, str) and url.startswith("http"),
                  f"status={r.get('status') if isinstance(r, dict) else type(r)} url={str(url)[:60]}")
        except Exception as e:  # noqa: BLE001 - report, don't crash the test
            check(f"official /v5/url quality={q} returns URL (no cookies)",
                  False, f"{type(e).__name__}: {e}")
    # 4. end-to-end official parse, no cookies, official path forced
    try:
        song = c._parsewithofficialapiv1(
            search_result=s0.raw_data.get("search", {}),
            song_info_flac=None, lossless_quality_is_sufficient=False)
        check("official parse (no cookies) yields playable song",
              bool(getattr(song, "with_valid_download_url", False)),
              f"{song.song_name} | {song.ext} | {song.file_size} | "
              f"{(song.download_url or '')[:60]}")
    except Exception as e:  # noqa: BLE001
        check("official parse (no cookies) yields playable song",
              False, f"{type(e).__name__}: {e}")
    print(f"\n{sum(PASS)}/{len(PASS)} checks passed")
    return 0 if all(PASS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
