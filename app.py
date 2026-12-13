'''
Function:
    A modern web-based music search / download / player powered by musicdl.

    The hard, slow part of musicdl is search: for every track it resolves the real
    audio URL (network round-trips), which is why a naive blocking call feels frozen.
    This server never blocks on that. It drives musicdl's per-result `_search` itself,
    watches the shared result list grow, and streams every track to the browser the
    instant it is resolved (Server-Sent Events). A per-source watchdog abandons any
    source that hangs, so one stuck platform can never freeze the whole UI.

Author:
    Built on top of CharlesPikachu/musicdl.
'''
import os
import re
import time
import traceback
import uuid
import json
import queue
import difflib
import threading
import base64
import hashlib
import hmac
import secrets
import requests
from urllib.parse import quote, unquote
from flask import Flask, request, Response, jsonify, redirect, send_file, send_from_directory, stream_with_context

try:
    from curl_cffi import requests as _cc_requests
except Exception:  # pragma: no cover - curl_cffi is in requirements.txt
    _cc_requests = None

from musicdl import musicdl

import library as _library
_library.init_db()

# 版本号唯一来源：每次发版只改这里，登录页的版本号从这里读，
# 不在 HTML 里写死，升级后自动变。
VERSION = "1.0.0.6"

# --- timeout safety net for musicdl internals --------------------------------
# Root cause of "search returns 0 / matching stuck at 0/N": musicdl's
# BaseMusicClient.get/post have NO timeout and retry 3x, and dozens of its
# direct requests.get/post calls (lyrics, third-party URL resolvers) also
# have none. When an upstream host stalls the TLS handshake (as
# c.musicapp.migu.cn/strategy/listen-url does from datacenter egress — plain
# requests ReadTimeouts after 15s, curl_cffi answers in ~3s), the worker
# thread hangs in ssl.read forever; the app's watchdog can only stop
# *waiting* for it, the result is lost and the thread leaks. Both patches
# below bound every musicdl HTTP call, so a stall fails fast instead.
try:
    from musicdl.modules.sources.base import BaseMusicClient as _BaseClient
    _orig_client_get = _BaseClient.get
    _orig_client_post = _BaseClient.post

    def _timed_client_get(self, url, **kwargs):
        kwargs.setdefault('timeout', (8, 20))
        return _orig_client_get(self, url, **kwargs)

    def _timed_client_post(self, url, **kwargs):
        kwargs.setdefault('timeout', (8, 20))
        return _orig_client_post(self, url, **kwargs)

    _BaseClient.get = _timed_client_get
    _BaseClient.post = _timed_client_post
except Exception:
    pass  # musicdl layout changed; per-call timeouts still apply elsewhere


def _timed_requests(func):
    def wrapper(url, **kwargs):
        kwargs.setdefault('timeout', (10, 20))
        return func(url, **kwargs)
    return wrapper


# only patch the module-level functions musicdl calls directly without a
# timeout (lyrics, third-party resolvers); app code passes explicit timeouts
requests.get = _timed_requests(requests.get)
requests.post = _timed_requests(requests.post)
requests.head = _timed_requests(requests.head)


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------
HERE = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(HERE, 'static')
# Linux / Docker: point this at a mounted volume to persist downloads.
DOWNLOAD_DIR = os.environ.get('DOWNLOAD_DIR') or os.path.join(HERE, 'downloads')
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
# play cache (v3.8): played audio is kept on disk for 24h, 5 GiB cap,
# least-recently-played evicted first. The ./cache bind mount in
# docker-compose.yml makes it survive container rebuilds.
CACHE_DIR = os.environ.get('CACHE_DIR') or os.path.join(HERE, 'cache')
os.makedirs(CACHE_DIR, exist_ok=True)
CACHE_TTL_SECONDS = 24 * 3600
CACHE_MAX_BYTES = 5 * 1024 ** 3

# ---------------------------------------------------------------------------
# NetEase VIP (MUSIC_U) — v4.4
# ---------------------------------------------------------------------------
# Your own NetEase VIP is used ONLY via env var, never hardcoded and never
# committed:
#   NETEASE_MUSIC_U=<MUSIC_U value from music.163.com cookies>
#   NETEASE_COOKIES="MUSIC_U=xxx; __csrf=yyy"   (full cookie string, optional)
# NETEASE_COOKIES takes precedence when both are set. A bare MUSIC_U value
# and a full "k=v; k=v" string are both accepted for NETEASE_MUSIC_U.
#
# Why this matters — musicdl's NeteaseMusicClient (repo/musicdl/modules/
# sources/netease.py, repo/musicdl/modules/utils/neteaseutils.py):
#   * no custom cookie  -> DEFAULT_COOKIES (a shared MUSIC_U) + third-party
#     resolvers first, official EAPI only as a fallback;
#   * custom cookie set -> _parsewithofficialapiv1() calls
#     interface3.music.163.com/eapi/song/enhance/player/url/v1 with your
#     cookie, trying MUSIC_QUALITIES from high to low
#     (jymaster / jyeffect / sky / hires / lossless / dolby / exhigh /
#     standard), so VIP-only tracks and high quality need YOUR cookie.
#   * fallback (v4.4, user requirement): other interfaces are KEPT.
#     Upstream musicdl skipped third-party resolvers entirely when a
#     custom cookie was set; that early return is removed in the vendored
#     netease.py in this repo. Order is now VIP official first in effect
#     (higher quality wins), third-party result kept when official fails
#     or returns no usable URL, and across sources JBSou / Migu / Bodian /
#     TuneHub still run in parallel — a NetEase failure never blocks them.
# The cookie is a login credential: never log it, never return it from any
# API, never put it in the repo. Only a sha256 fingerprint prefix is ever
# exposed, for telling which cookie is loaded. Restart after changing it:
# ClientManager caches the built Netease client for the process lifetime.
def _parse_cookie_string(raw):
    '''"MUSIC_U=xxx; __csrf=yyy" or a bare MUSIC_U value -> dict.'''
    raw = (raw or '').strip()
    if not raw:
        return {}
    if '=' not in raw and ';' not in raw:
        return {'MUSIC_U': raw}
    out = {}
    for part in raw.split(';'):
        part = part.strip()
        if not part or '=' not in part:
            continue
        k, v = part.split('=', 1)
        k, v = k.strip(), v.strip().strip('"')
        if k and v:
            out[k] = v
    return out


def _netease_cookies():
    '''Your NetEase cookies as a dict, or {} when not configured.'''
    full = _parse_cookie_string(os.environ.get('NETEASE_COOKIES') or '')
    if full.get('MUSIC_U'):
        return full
    single = _parse_cookie_string(os.environ.get('NETEASE_MUSIC_U') or '')
    if single.get('MUSIC_U'):
        return single
    return {}


def _netease_cookie_fingerprint():
    '''First 8 hex of sha256(MUSIC_U); safe to show in logs/status.'''
    cookies = _netease_cookies()
    if not cookies.get('MUSIC_U'):
        return None
    return hashlib.sha256(cookies['MUSIC_U'].encode()).hexdigest()[:8]


# ---------------------------------------------------------------------------
# Kugou (酷狗畅听版 token) — v5.1
# ---------------------------------------------------------------------------
# Your own Kugou lite token, used ONLY via env var, never hardcoded and
# never committed:
#   KUGOU_TOKEN=<token from a Kugou login>
#   KUGOU_USERID=<userid, e.g. 43811982>
#   KUGOU_COOKIES="token=xxx; userid=123"   (full cookie string, optional)
# KUGOU_COOKIES takes precedence when both are set.
#
# How the token was obtained (2026-12-09): the lite app (畅听版) has no
# QR-scan entry, and the WeChat QR code expires in ~2-3 minutes, too
# short for a chat round-trip (expired twice). Phone + SMS code login
# worked: send a code with the KuGouMusicApi captcha_sent module, then
# login_cellphone exchanges it for token + userid. The token is for the
# lite platform (platform=lite, appid 3116) and was verified to belong to
# the user's 畅听版 account (userid matched).
#
# What the token does and does NOT do (verified 2026-12-09 on ir4c):
#   * without a token, official /v5/url answers errcode 20028 for every
#     quality ("本次请求需要验证") — nothing plays at all;
#   * with the token, the gate opens (no more 20028) but the account is
#     free (vip_type=0), so VIP-gated songs answer status 2 with
#     fail_process ['pkg', 'buy'] and no URL — the token alone does NOT
#     buy VIP quality. Non-VIP songs can still play through it.
#   * third-party resolvers stay as a fallback (they are mostly
#     unreachable from overseas egress, so Kugou usually yields nothing
#     for VIP songs — that is an account/egress limit, not a bug).
# The token is a login credential: never log it, never return it from any
# API, never put it in the repo. Only a sha256 fingerprint prefix is ever
# exposed. Kugou tokens last ~2 months; refresh with the /v5/login_by_token
# flow (KuGouMusicApi refreshToken) when /api/kugou/status says invalid.
# Restart after changing it: ClientManager caches the Kugou client.
def _kugou_cookies():
    '''Your Kugou cookies as a dict, or {} when not configured.'''
    full = _parse_cookie_string(os.environ.get('KUGOU_COOKIES') or '')
    if full.get('token') and full.get('userid'):
        cookies = {'token': full['token'], 'userid': full['userid']}
        for src, dst in (('dfid', 'dfid'), ('KUGOU_API_MID', 'KUGOU_API_MID'), ('mid', 'KUGOU_API_MID')):
            if full.get(src):
                cookies[dst] = full[src]
        return cookies
    token = (os.environ.get('KUGOU_TOKEN') or '').strip()
    userid = (os.environ.get('KUGOU_USERID') or '').strip()
    if token and userid:
        cookies = {'token': token, 'userid': userid}
        dfid = (os.environ.get('KUGOU_DFID') or '').strip()
        mid = (os.environ.get('KUGOU_MID') or '').strip()
        if dfid:
            cookies['dfid'] = dfid
        if mid:
            cookies['KUGOU_API_MID'] = mid
        return cookies
    return {}


_KUGOU_SESSION_CACHE = None


def _kugou_session_cookies():
    '''Token cookies plus a registered lite device identity (cached).

    Verified 2026-12-13 on ir4c: a fresh register_dev dfid/mid turns
    /v5/url from errcode 20028 (risk verification) into a normal
    status=2 entitlement answer. The old code randomised dfid on every
    request and sent mid='-', which could re-trigger verification.
    Registration failure is non-fatal: fall back to token-only cookies.
    '''
    global _KUGOU_SESSION_CACHE
    cookies = _kugou_cookies()
    if not cookies:
        return {}
    cache_key = (cookies.get('token'), cookies.get('userid'),
                  cookies.get('dfid'), cookies.get('KUGOU_API_MID'))
    if _KUGOU_SESSION_CACHE and _KUGOU_SESSION_CACHE[0] == cache_key:
        return dict(_KUGOU_SESSION_CACHE[1])
    session_cookies = dict(cookies)
    try:
        from musicdl.modules.utils.kugouutils import KugouMusicClientUtils
        if not session_cookies.get('KUGOU_API_GUID') or not session_cookies.get('KUGOU_API_MID'):
            device = KugouMusicClientUtils.initdevice({})
            for key in ('KUGOU_API_GUID', 'KUGOU_API_MAC', 'KUGOU_API_DEV'):
                session_cookies.setdefault(key, device[key])
            session_cookies.setdefault('KUGOU_API_MID', device['KUGOU_API_MID'])
        if not session_cookies.get('dfid'):
            import requests as _requests
            KugouMusicClientUtils.registerdevice(
                _requests.Session(), session_cookies,
                request_overrides={'timeout': (3, 10)})
    except Exception:
        pass
    _KUGOU_SESSION_CACHE = (cache_key, dict(session_cookies))
    return dict(session_cookies)


def _kugou_cookie_fingerprint():
    '''First 8 hex of sha256(token); safe to show in logs/status.'''
    cookies = _kugou_cookies()
    if not cookies.get('token'):
        return None
    return hashlib.sha256(cookies['token'].encode()).hexdigest()[:8]


# 稻香 (Jay Chou) — a VIP-gated song, used only as a probe for the status
# endpoint. The probe never plays it; it only reads what /v5/url answers.
_KUGOU_PROBE_HASH = '8909e1809908cd8e3bf6cf85d98b93f0'


def _kugou_account_status():
    '''Check your Kugou token against the official /v5/url, without leaking it.

    Returns {'configured', 'valid', 'can_play_vip', 'user_id',
    'fingerprint', 'message'}. valid means the token was accepted
    (no errcode 20028). can_play_vip means /v5/url actually returned a
    playable FLAC URL for the probe song — a free account answers
    status 2 / fail_process ['pkg', 'buy'] instead, which is valid but
    not VIP. Re-login (phone + SMS code) when valid is False.
    '''
    cookies = _kugou_cookies()
    fp = _kugou_cookie_fingerprint()
    base = {'configured': bool(cookies), 'valid': False, 'can_play_vip': False,
            'user_id': cookies.get('userid') if cookies else None,
            'fingerprint': fp}
    if not cookies:
        return dict(base, message='未配置 KUGOU_TOKEN，酷狗走默认身份 + 第三方解析（官方接口会返回 20028）')
    try:
        from musicdl.modules.utils.kugouutils import KugouMusicClientUtils
        client = MANAGER.client('KugouMusicClient')
        result = KugouMusicClientUtils.getsongurl(
            client.session, hash_value=_KUGOU_PROBE_HASH, quality='flac',
            cookies=_kugou_session_cookies(),
            request_overrides={'timeout': (3, 8)})
    except Exception as err:
        return dict(base, message=f'酷狗官方接口请求失败：{type(err).__name__}')
    if not isinstance(result, dict):
        return dict(base, message='酷狗官方接口返回异常，请稍后重试')
    error_code = result.get('error_code') or result.get('errcode')
    if error_code in (20017, 20018):
        return dict(base, message=f'Token 已失效（官方返回 {error_code}，登录失效），请重新登录拿新的 token')
    if error_code == 20028:
        return dict(base, message='Token 未通过验证（官方返回 20028，需要验证），请重新登录拿新的 token')
    url = result.get('url') or result.get('backupUrl') or ''
    if isinstance(url, (list, tuple)):
        url = url[0] if url else ''
    if isinstance(url, str) and url.startswith('http'):
        return dict(base, valid=True, can_play_vip=True,
                    message='Token 有效，且该账号能拿到 VIP 音质（FLAC）')
    fail = result.get('fail_process') or []
    if result.get('status') == 2 or 'pkg' in fail or 'buy' in fail:
        return dict(base, valid=True,
                    message='Token 有效，但该账号不是 VIP（官方返回“需要购买套餐”），VIP 歌拿不到完整音质，非 VIP 歌仍可播')
    return dict(base, valid=True,
                message=f'Token 有效，但本次探针未返回播放链接（status={result.get("status")}），请换首歌再试')

# All 57 clients musicdl registers, minus the ones that cannot run without extra
# credentials (they raise on __init__, so they must never be built blindly).
GROUPS = [
    ('cn',     '华语主流'),
    ('global', '国际流媒体'),
    ('audio',  '有声书 / 电台'),
    ('agg',    '聚合搜索'),
    ('third',  '第三方站点'),
]

SUPPORTED_SOURCES = {
    # ---- 华语主流 --------------------------------------------------------
    'MiguMusicClient':      {'label': '咪咕音乐',   'short': 'Migu',      'group': 'cn', 'site': 'music.migu.cn',    'default': False},
    'NeteaseMusicClient':   {'label': '网易云音乐', 'short': 'Netease',   'group': 'cn', 'site': 'music.163.com',    'default': False},
    'QQMusicClient':        {'label': 'QQ音乐',     'short': 'QQ',        'group': 'cn', 'site': 'y.qq.com',         'default': False},
    'KugouMusicClient':     {'label': '酷狗音乐',   'short': 'Kugou',     'group': 'cn', 'site': 'kugou.com',        'default': False},
    'KuwoMusicClient':      {'label': '酷我音乐',   'short': 'Kuwo',      'group': 'cn', 'site': 'kuwo.cn',          'default': False},
    'QianqianMusicClient':  {'label': '千千音乐',   'short': 'Qianqian',  'group': 'cn', 'site': 'music.taihe.com',  'default': False},
    'BilibiliMusicClient':  {'label': '哔哩哔哩',   'short': 'Bilibili',  'group': 'cn', 'site': 'bilibili.com',     'default': False},
    'SodaMusicClient':      {'label': '汽水音乐',   'short': 'Soda',      'group': 'cn', 'site': 'douyin.com/qishui','default': False},
    'BodianMusicClient':    {'label': '波点音乐',   'short': 'Bodian',    'group': 'cn', 'site': 'bodian.kuwo.cn',   'default': False},
    'StreetVoiceMusicClient':{'label': '街声',      'short': 'StreetVoice','group': 'cn','site': 'streetvoice.cn',   'default': False},
    'FiveSingMusicClient':  {'label': '5sing',      'short': '5sing',     'group': 'cn', 'site': '5sing.kugou.com',  'default': False},
    'MOOVMusicClient':      {'label': 'MOOV',       'short': 'MOOV',      'group': 'cn', 'site': 'moov.hk',          'default': False},
    # ---- 国际流媒体 ------------------------------------------------------
    'YouTubeMusicClient':   {'label': 'YouTube Music', 'short': 'YouTube','group': 'global', 'site': 'music.youtube.com', 'default': False},
    'SpotifyMusicClient':   {'label': 'Spotify',    'short': 'Spotify',   'group': 'global', 'site': 'open.spotify.com', 'default': False},
    'AppleMusicClient':     {'label': 'Apple Music','short': 'Apple',     'group': 'global', 'site': 'music.apple.com',  'default': False},
    'DeezerMusicClient':    {'label': 'Deezer',     'short': 'Deezer',    'group': 'global', 'site': 'deezer.com',       'default': False},
    'QobuzMusicClient':     {'label': 'Qobuz',      'short': 'Qobuz',     'group': 'global', 'site': 'play.qobuz.com',   'default': False},
    'JooxMusicClient':      {'label': 'JOOX',       'short': 'JOOX',      'group': 'global', 'site': 'joox.com',         'default': False},
    'SoundCloudMusicClient':{'label': 'SoundCloud','short': 'SoundCloud','group': 'global', 'site': 'soundcloud.com',   'default': False},
    'JamendoMusicClient':   {'label': 'Jamendo',    'short': 'Jamendo',   'group': 'global', 'site': 'jamendo.com',      'default': False},
    'FMAMusicClient':       {'label': 'Free Music Archive', 'short': 'FMA','group': 'global','site': 'freemusicarchive.org','default': False},
    'AudiusMusicClient':    {'label': 'Audius',     'short': 'Audius',    'group': 'global', 'site': 'audius.co',        'default': False},
    'JioSaavnMusicClient':  {'label': 'JioSaavn',   'short': 'JioSaavn',  'group': 'global', 'site': 'jiosaavn.com',     'default': False},
    'CCMixterMusicClient':  {'label': 'ccMixter',   'short': 'ccMixter',  'group': 'global', 'site': 'ccmixter.org',     'default': False},
    'OpenGameArtMusicClient':{'label': 'OpenGameArt','short': 'OpenGameArt','group': 'global','site': 'opengameart.org','default': False},
    'WikimediaCommonsMusicClient':{'label': '维基共享', 'short': 'Wikimedia','group': 'global','site': 'commons.wikimedia.org','default': False},
    'SunoMusicClient':      {'label': 'Suno',       'short': 'Suno',      'group': 'global', 'site': 'suno.com',         'default': False},
    # ---- 有声书 / 电台 ---------------------------------------------------
    'XimalayaMusicClient':  {'label': '喜马拉雅',   'short': 'Ximalaya',  'group': 'audio', 'site': 'ximalaya.com',     'default': False},
    'LizhiMusicClient':     {'label': '荔枝FM',     'short': 'Lizhi',     'group': 'audio', 'site': 'lizhi.fm',         'default': False},
    'QingtingMusicClient':  {'label': '蜻蜓FM',     'short': 'Qingting',  'group': 'audio', 'site': 'qingting.fm',      'default': False},
    'LRTSMusicClient':      {'label': '懒人听书',   'short': 'LRTS',      'group': 'audio', 'site': 'lrts.me',          'default': False},
    'ITunesMusicClient':    {'label': 'iTunes 播客','short': 'iTunes',    'group': 'audio', 'site': 'apple.com/itunes','default': False},
    # ---- 聚合搜索 --------------------------------------------------------
    'MP3JuiceMusicClient':  {'label': 'MP3Juice',   'short': 'MP3Juice',  'group': 'agg', 'site': 'mp3juice.co',       'default': False},
    'TuneHubMusicClient':   {'label': 'TuneHub',    'short': 'TuneHub',   'group': 'agg', 'site': 'tunehub.sayqz.com', 'default': False},
    'GDStudioMusicClient':  {'label': 'GDStudio',   'short': 'GDStudio',  'group': 'agg', 'site': 'music.gdstudio.xyz','default': False},
    'MyFreeMP3MusicClient': {'label': 'MyFreeMP3',  'short': 'MyFreeMP3', 'group': 'agg', 'site': 'myfreemp3.com.cn',  'default': False},
    'JBSouMusicClient':     {'label': 'JBSou',      'short': 'JBSou',     'group': 'agg', 'site': 'jbsou.cn',          'default': True},
    'XiaoBaiMusicClient':   {'label': 'XiaoBai',    'short': 'XiaoBai',   'group': 'agg', 'site': 'music.90svip.cn',   'default': False},
    # ---- 第三方站点 ------------------------------------------------------
    'MituMusicClient':      {'label': 'QQMP3',      'short': 'QQMP3',     'group': 'third', 'site': 'qqmp3.vip',        'default': False},
    'BuguyyMusicClient':    {'label': 'Buguyy',     'short': 'Buguyy',    'group': 'third', 'site': 'buguyy.top',       'default': False},
    'GequbaoMusicClient':   {'label': '歌曲宝',     'short': 'Gequbao',   'group': 'third', 'site': 'gequbao.com',      'default': False},
    'YinyuedaoMusicClient': {'label': '1MP3',       'short': '1MP3',      'group': 'third', 'site': '1mp3.top',         'default': False},
    'FangpiMusicClient':    {'label': 'Fangpi',     'short': 'Fangpi',    'group': 'third', 'site': 'fangpiw.com',      'default': False},
    'GequhaiMusicClient':   {'label': '歌曲海',     'short': 'Gequhai',   'group': 'third', 'site': 'gequhai.com',      'default': False},
    'HTQYYMusicClient':     {'label': 'HTQYY',      'short': 'HTQYY',     'group': 'third', 'site': 'htqyy.com',        'default': False},
    'TwoT58MusicClient':    {'label': '2T58',       'short': '2T58',      'group': 'third', 'site': '2t58.com',         'default': False},
    'YinyuekuMusicClient':  {'label': '音乐库',     'short': 'Yinyueku',  'group': 'third', 'site': 'yinyueku.cn',      'default': False},
    'GequkeMusicClient':    {'label': '歌曲客',     'short': 'Gequke',    'group': 'third', 'site': 'gequke.com',       'default': False},
    'MGMP3MusicClient':     {'label': 'MGMP3',      'short': 'MGMP3',     'group': 'third', 'site': 'mgmp3.top',        'default': False},
    'LeedodoMusicClient':   {'label': 'Leedodo',    'short': 'Leedodo',   'group': 'third', 'site': 'music.leedodo.com','default': False},
    'SgogoMusicClient':     {'label': 'Sgogo',      'short': 'Sgogo',     'group': 'third', 'site': 'sgogo.com',        'default': False},
    'XMFWAVMusicClient':    {'label': 'XMFWAV',     'short': 'XMFWAV',    'group': 'third', 'site': 'xmfwav.com',       'default': False},
}

# Registered by musicdl but unusable here: they raise in __init__ unless extra
# credentials are supplied, and building one would abort the whole client set.
UNAVAILABLE_SOURCES = {
    'TIDALMusicClient':     {'label': 'TIDAL',  'group': 'global', 'site': 'tidal.com',
                             'reason': '需要登录 Cookie（default_search_cookies）才能初始化'},
    'XiagebaMusicClient':   {'label': '下歌吧', 'group': 'third',  'site': 'xiageba.liumingye.cn',
                             'reason': '需要配置 quark_parser_config（夸克网盘 Cookie）'},
    'FiveSongMusicClient':  {'label': '5song',  'group': 'third',  'site': '5song.xyz',
                             'reason': '需要配置 quark_parser_config（夸克网盘 Cookie）'},
    'KKWSMusicClient':      {'label': 'KKWS',   'group': 'third',  'site': 'kkws.cc',
                             'reason': '需要配置 quark_parser_config（夸克网盘 Cookie）'},
    'HeishanMusicClient':   {'label': 'Heishan', 'group': 'third', 'site': '163cn.cc',
                             'reason': '需要配置 quark_parser_config（夸克网盘 Cookie）'},
}

SOURCE_ORDER = list(SUPPORTED_SOURCES.keys())

# ---------------------------------------------------------------------------
# v4.3: automatic source selection — the user never picks a source and never
# sees one. Two signals, both live, both in-memory only:
#   * health learned from real traffic: per-source EMA of "time to a
#     confident match" + recent success rate (a slow/failing source gets a
#     shorter budget and sorts last);
#   * request region from Cloudflare's CF-IPCountry header when the proxy
#     supplies it (our Worker strips cf-* headers, so it is often absent —
#     then the live latency race below is what adapts to the user's network).
# The client IP itself is read transiently inside one request (to tell
# loopback/private traffic apart) and is NEVER stored, logged or written
# to the library. There is no IP database and no external lookup.
# ---------------------------------------------------------------------------
SOURCE_HEALTH = {}
HEALTH_LOCK = threading.Lock()


def _health_record(source, elapsed, ok):
    with HEALTH_LOCK:
        h = SOURCE_HEALTH.setdefault(source, {'ema': 8.0, 'ok': 0, 'n': 0})
        h['ema'] = 0.7 * h['ema'] + 0.3 * elapsed
        h['n'] += 1
        if ok:
            h['ok'] += 1


def _health_score(source):
    h = SOURCE_HEALTH.get(source)
    if not h or h['n'] == 0:
        return 8.0
    rate = h['ok'] / h['n']
    return h['ema'] + (0.0 if rate >= 0.5 else 6.0) + (0.0 if h['n'] >= 3 else 1.0)


def _client_region():
    ''''CN' when Cloudflare says the request comes from China, else None.
    The IP itself is never stored or logged; only this coarse header value
    is used, and only for this request.'''
    try:
        cc = (request.headers.get('CF-IPCountry') or '').strip().upper()
        if cc:
            return cc
    except Exception:
        pass
    return None


def _source_budget(source, region):
    '''Wall-clock budget for one source in a match race. Mainland sources
    get more time for CN requests, aggregators more time otherwise; a
    source that has been slow lately gets a shorter leash.'''
    group = SUPPORTED_SOURCES.get(source, {}).get('group')
    if region == 'CN':
        base = 12.0 if group == 'cn' else 8.0
    else:
        base = 12.0 if group == 'agg' else 6.0
    if SOURCE_HEALTH.get(source, {}).get('ema', 8.0) > 10:
        base = min(base, 7.0)
    return max(4.0, base)


def _auto_sources(candidates=None):
    '''Order candidate sources by live health, region match second.'''
    region = _client_region()
    pool = [s for s in (candidates or list(SUPPORTED_SOURCES))
            if s in SUPPORTED_SOURCES]
    def key(s):
        region_match = (region == 'CN') == (
            SUPPORTED_SOURCES.get(s, {}).get('group') == 'cn')
        return (_health_score(s), 0 if region_match else 1)
    return sorted(pool, key=key)


# v5.5: only complete-song official sources. Bodian/JBSou/TuneHub and the
# other aggregators are blocked: they too often return preview clips.
MATCH_SOURCES = ['NeteaseMusicClient', 'KugouMusicClient', 'MiguMusicClient']
BLOCKED_SOURCES = {'BodianMusicClient', 'JBSouMusicClient', 'TuneHubMusicClient'}


def _match_sources():
    '''Playlist-matching sources: the original four are always kept.

    When a VIP cookie is configured, NeteaseMusicClient is ADDED (not
    substituted) so a VIP track can match at high quality first; if
    NetEase finds nothing, the other four still run in parallel and
    _match_entry keeps the first confident match. When no VIP cookie
    is set, the list is exactly the original MATCH_SOURCES.
    '''
    return list(MATCH_SOURCES)

SEARCH_SIZE_PER_SOURCE = 4       # v5.4: fewer candidates per source; each
                                 # candidate parse is a network round-trip
SEARCH_LOCAL_LIMIT = 20        # v4.8: local library rows shown first, at most
SEARCH_TOTAL_CAP = 24          # v5.4: enough choice without waiting for 40
PER_SOURCE_TIMEOUT = 15          # v5.6: 3-source search budget; the old
                                 # 60s made every search wait for the slowest
                                 # of all 52 sources when results were < cap
SEARCH_FALLBACK_TIMEOUT = 15     # second wave, only when primary is thin
SEARCH_FALLBACK_MIN_RESULTS = 5  # start wave 2 only below this many results
# v5.3 fast allocation: search used to start ALL 52 supported sources at
# once (the 'default' flag was ignored), each resolving up to 8 candidates.
# Now wave 1 is the sources that actually work for this account/egress;
# the remaining sources are a fallback wave, not the default.
SEARCH_PRIMARY_SOURCES = ['NeteaseMusicClient', 'KugouMusicClient',
                          'MiguMusicClient']
RESULT_EXT_TO_MIME = {
    'mp3': 'audio/mpeg', 'flac': 'audio/flac', 'wav': 'audio/wav',
    'm4a': 'audio/mp4', 'aac': 'audio/aac', 'ape': 'audio/x-ape', 'ogg': 'audio/ogg',
}


# ---------------------------------------------------------------------------
# musicdl client manager (one MusicClient, lazily built, holds all sources)
# ---------------------------------------------------------------------------
class ClientManager:
    '''Builds clients on demand, one per source.

    musicdl can construct all 57 sources at once, but that costs ~10s and a
    single unconfigured source raises and aborts the whole batch. Building
    lazily keeps the first search instant and isolates failures.
    '''
    def __init__(self):
        self._lock = threading.Lock()
        self._clients = {}

    def _build(self, source):
        # musicdl's own search/parse/download use plain `requests` unless these
        # flags are set; plain requests' TLS fingerprint is dropped at the
        # handshake by NetEase/QQ/Kugou-class hosts from this server's egress
        # (SSLEOFError), which is why search returned 0 results on every
        # source. curl_cffi impersonates Chrome and is already a dependency.
        cfg = {source: {'search_size_per_source': SEARCH_SIZE_PER_SOURCE,
                        'disable_print': True,
                        'max_retries': 1,
                        'enable_search_curl_cffi': True,
                        'enable_parse_curl_cffi': True,
                        'enable_download_curl_cffi': True}}
        # v4.4 NetEase VIP: only NeteaseMusicClient gets your MUSIC_U, and
        # only when NETEASE_MUSIC_U / NETEASE_COOKIES is set. musicdl then
        # uses the official EAPI with your cookie instead of the shared
        # default + third-party resolvers. No cookie -> behaviour unchanged.
        if source == 'NeteaseMusicClient':
            _vip = _netease_cookies()
            if _vip:
                cfg[source].update({
                    'default_search_cookies': dict(_vip),
                    'default_parse_cookies': dict(_vip),
                    'default_download_cookies': dict(_vip),
                })
        # v5.1 Kugou token: only KugouMusicClient gets your token + userid,
        # and only when KUGOU_TOKEN / KUGOU_USERID (or KUGOU_COOKIES) is
        # set. musicdl then sends your token to the official /v5/url
        # instead of failing with errcode 20028. No token -> behaviour
        # unchanged (default lite identity + third-party resolvers).
        if source == 'KugouMusicClient':
            _kg = _kugou_session_cookies()
            if _kg:
                cfg[source].update({
                    'default_search_cookies': dict(_kg),
                    'default_parse_cookies': dict(_kg),
                    'default_download_cookies': dict(_kg),
                })
        mc = musicdl.MusicClient(music_sources=[source], init_music_clients_cfg=cfg)
        client = mc.music_clients[source]
        if source == 'NeteaseMusicClient':
            client._soundtrack_fast_parse = True
        return client

    def client(self, source):
        with self._lock:
            client = self._clients.get(source)
            if client is None:
                client = self._build(source)
                self._clients[source] = client
            return client


MANAGER = ClientManager()


# ---------------------------------------------------------------------------
# in-memory registry: token -> resolved track (so play/download need no re-search)
# ---------------------------------------------------------------------------
class TrackRegistry:
    def __init__(self):
        self._lock = threading.Lock()
        self._tracks = {}

    def add(self, song_info, source):
        token = uuid.uuid4().hex[:16]
        client = MANAGER.client(source)
        headers = dict(getattr(client, 'default_download_headers', {}) or {})
        headers.update(dict(getattr(song_info, 'default_download_headers', {}) or {}))
        cookies = dict(getattr(client, 'default_download_cookies', {}) or {})
        cookies.update(dict(getattr(song_info, 'default_download_cookies', {}) or {}))
        with self._lock:
            self._tracks[token] = {
                'song_info': song_info,
                'source': source,
                'headers': headers,
                'cookies': cookies,
            }
        return token

    def get(self, token):
        with self._lock:
            return self._tracks.get(token)


REGISTRY = TrackRegistry()


class _NullProgress:
    '''A no-op stand-in for rich.Progress so we can call musicdl's `_search`
    without rendering anything to a terminal.'''
    def add_task(self, *a, **k): return 0
    def update(self, *a, **k): pass
    def advance(self, *a, **k): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def __getattr__(self, _): return lambda *a, **k: None


def _is_preview(song):
    '''True when this SongInfo's audio is only a short preview clip (~29s /
    60s Bodian audition, ~30s/45s JBSou clip), not the full recording.
    See library.is_preview_song_dict for the rule and why duration metadata
    and file size alone are NOT reliable signals.'''
    try:
        return bool(_library.is_preview_song_dict(song.todict()))
    except Exception:
        return False


def _timing_log(message):
    '''v5.9: one-line timing logs for locating slow search/playback.'''
    print(f'[timing] {message}', flush=True)


SOURCE_LABELS = {'NeteaseMusicClient': '网易云', 'KugouMusicClient': '酷狗', 'MiguMusicClient': '咪咕'}

def _track_payload(song_info, token, source=None):
    '''Serialize a SongInfo into the minimal JSON the frontend needs.'''
    def s(v):
        return '' if v is None else str(v)
    ext = s(song_info.ext).lower().lstrip('.')
    return {
        'token': token,
        'song_name': s(song_info.song_name) or '未知曲目',
        'singers': s(song_info.singers) or '未知艺人',
        'album': s(song_info.album),
        'ext': ext,
        'file_size': s(song_info.file_size),
        'duration': s(song_info.duration),
        'cover_url': s(song_info.cover_url),
        'has_lyric': bool(getattr(song_info, 'lyric', None)),
        'lossless': ext in {'flac', 'wav', 'ape', 'alac'},
        'preview_only': _is_preview(song_info),
        'source_label': SOURCE_LABELS.get(source, ''),
        'latency_ms': int((SOURCE_HEALTH.get(source) or {}).get('ema', 0) * 1000) if source else 0,
    }


# ---------------------------------------------------------------------------
# streaming search: drive musicdl per result, emit each track as it resolves
# ---------------------------------------------------------------------------
_SEARCH_CACHE = {}
_SEARCH_CACHE_LOCK = threading.Lock()
_SEARCH_CACHE_TTL = 600


def search_stream(keyword, sources, fallback_sources=None):
    '''v6.5: 10-minute result cache. Repeat searches replay instantly;
    tokens stay valid in the registry.'''
    key = _norm(keyword)
    now = time.time()
    with _SEARCH_CACHE_LOCK:
        hit = _SEARCH_CACHE.get(key)
    if hit and now - hit[0] < _SEARCH_CACHE_TTL and not fallback_sources:
        _timing_log(f'search cache-hit keyword={keyword!r} results={hit[2]}')
        yield from hit[1]
        return
    msgs = []
    total = 0
    for msg in _search_stream_uncached(keyword, sources, fallback_sources):
        msgs.append(msg)
        if msg.startswith('event: result'):
            total += 1
        yield msg
    if total > 0 and not fallback_sources:
        with _SEARCH_CACHE_LOCK:
            if len(_SEARCH_CACHE) > 200:
                _SEARCH_CACHE.clear()
            _SEARCH_CACHE[key] = (time.time(), msgs, total)


def _search_stream_uncached(keyword, sources, fallback_sources=None):
    '''Generator yielding SSE messages. Local library hits go first, then
    every source runs concurrently; each resolved track is pushed the
    moment musicdl appends it to its result list.'''
    out = queue.Queue()
    seen_identifiers = set()
    seen_lock = threading.Lock()
    active = {'n': 0}
    stop = {'flag': False}   # v4.8: set once the result cap is hit
    fallback_pending = {'flag': bool(fallback_sources)}

    def emit(event, data):
        out.put(f'event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n')

    # v4.8 local-first: show what the library already has, instantly,
    # before any network source answers. Local rows get fresh tokens;
    # their stored URLs may be expired, but the stream handler re-resolves
    # them on play (v4.7). Identifiers are registered first so the network
    # race does not show the same song twice.
    try:
        local_rows = _library.search_tracks(_norm(keyword), SEARCH_LOCAL_LIMIT)
    except Exception:
        local_rows = []
    for row in local_rows:
        try:
            song = _library.rebuild_song(row)
            if song is None:
                continue
            url = getattr(song, 'download_url', None)
            if not isinstance(url, str) or not url.startswith('http'):
                continue
            if _is_preview(song) or _is_lossless(song):
                continue  # v5.5/v5.8: no preview clips, no slow FLAC
            ident = str(getattr(song, 'identifier', None))
            with seen_lock:
                if ident in seen_identifiers:
                    continue
                seen_identifiers.add(ident)
            src = row.get('source') or ''
            if src not in SUPPORTED_SOURCES:
                src = ('NeteaseMusicClient' if 'NeteaseMusicClient' in SUPPORTED_SOURCES
                       else next(iter(SUPPORTED_SOURCES), ''))
            token = REGISTRY.add(song, src)
            payload = _track_payload(song, token, src)
            emit('result', payload)
        except Exception:
            continue

    def run_source(source, timeout=PER_SOURCE_TIMEOUT):
        source_t0 = time.time()
        try:
            client = MANAGER.client(source)
            progress = _NullProgress()
            try:
                search_urls = client._constructsearchurls(keyword=keyword, rule={}, request_overrides={})
            except Exception as err:
                emit('source_error', {'source': source, 'message': str(err)})
                return
            buckets = [[] for _ in search_urls]
            threads = []
            for i, url in enumerate(search_urls):
                t = threading.Thread(
                    target=_safe_search,
                    args=(client, keyword, url, buckets[i], progress),
                    daemon=True,
                )
                t.start()
                threads.append(t)

            deadline = time.time() + timeout
            cursors = [0] * len(buckets)
            count = 0
            while True:
                if stop['flag']:
                    break
                drained = _drain(buckets, cursors, source, seen_identifiers, seen_lock, emit)
                count += drained
                alive = any(t.is_alive() for t in threads)
                if not alive or time.time() > deadline:
                    break
                time.sleep(0.12)
            # final flush of anything that landed at the very end
            count += _drain(buckets, cursors, source, seen_identifiers, seen_lock, emit)
            timed_out = any(t.is_alive() for t in threads)
            _timing_log(f'search source={source} keyword={keyword!r} sec={time.time()-source_t0:.2f} count={count} timed_out={timed_out}')
            emit('source_done', {'source': source, 'count': count, 'timed_out': timed_out})
        except Exception as err:
            emit('source_error', {'source': source, 'message': str(err)})
        finally:
            with seen_lock:
                active['n'] -= 1
                if active['n'] == 0 and not fallback_pending['flag']:
                    out.put(None)  # sentinel: all sources finished

    valid = [s for s in SOURCE_ORDER if s in sources]
    fallback = [s for s in SOURCE_ORDER
                if s in (fallback_sources or []) and s not in valid]
    if not valid and not fallback:
        yield 'event: done\ndata: {"count": 0}\n\n'
        return

    def start_wave(wave, timeout):
        with seen_lock:
            active['n'] += len(wave)
        for source in wave:
            emit('source_start', {'source': source,
                                  'label': SUPPORTED_SOURCES[source]['label']})
            # v6.0: Kugou/Migu rarely add results for VIP-heavy keywords and
            # kept the spinner alive ~5.7s; cap them, NetEase keeps budget.
            budget = min(timeout, 6) if source in ('KugouMusicClient', 'MiguMusicClient') else timeout
            threading.Thread(target=run_source, args=(source, budget),
                             daemon=True).start()

    start_wave(valid, PER_SOURCE_TIMEOUT)
    primary_done = 0
    done_sources = set()
    fallback_started = False
    total = 0
    while True:
        msg = out.get()
        if msg is None:
            break
        if msg.startswith('event: result'):
            total += 1
        if msg.startswith('event: source_done') or msg.startswith('event: source_error'):
            try:
                done_source = json.loads(msg.split('data: ', 1)[1]).get('source')
            except Exception:
                done_source = None
            if done_source in valid:
                primary_done += 1
                done_sources.add(done_source)
        yield msg
        # Wave 2 only when wave 1 finished thin; otherwise the search ends
        # with the primary sources instead of waiting on 46 extra sites.
        if (not fallback_started and fallback and valid
                and primary_done >= len(valid)):
            fallback_started = True
            fallback_pending['flag'] = False
            if total < SEARCH_FALLBACK_MIN_RESULTS:
                start_wave(fallback, SEARCH_FALLBACK_TIMEOUT)
            elif active['n'] == 0:
                out.put(None)
        if total >= 4 and 'NeteaseMusicClient' in done_sources:
            # v6.0: enough playable results; do not wait for Kugou's tail.
            stop['flag'] = True
            break
        if total >= SEARCH_TOTAL_CAP:
            # v4.8: enough results — stop the network race early instead of
            # waiting up to 60s for the slowest source; its threads are
            # daemons and exit on their own deadline.
            stop['flag'] = True
            break
    yield f'event: done\ndata: {{"count": {total}}}\n\n'


def _safe_search(client, keyword, url, bucket, progress):
    '''Call musicdl's private `_search` defensively.

    The signature of `_search` differs between musicdl versions and between
    sources (some accept `progress_id`, most newer ones dropped it), so bind
    only the keyword arguments the resolved method actually declares.
    '''
    try:
        import inspect
        try:
            params = inspect.signature(client._search).parameters
        except (TypeError, ValueError):
            params = None
        kwargs = dict(keyword=keyword, search_url=url, request_overrides={}, song_infos=bucket)
        if params is None or 'progress' in params:
            kwargs['progress'] = progress
        if params is not None and 'progress_id' in params:
            kwargs['progress_id'] = 0
        client._search(**kwargs)
    except Exception:
        pass


def _drain(buckets, cursors, source, seen, lock, emit):
    '''Emit every newly-appeared track across all page buckets; dedup by id.'''
    emitted = 0
    for i, bucket in enumerate(buckets):
        while cursors[i] < len(bucket):
            song_info = bucket[cursors[i]]
            cursors[i] += 1
            if _is_preview(song_info) or _is_lossless(song_info):
                continue  # v5.5/v5.8: no preview clips, no slow FLAC
            try:
                ident = str(getattr(song_info, 'identifier', None))
                with lock:
                    if ident in seen:
                        continue
                    seen.add(ident)
                token = REGISTRY.add(song_info, source)
                emit('result', _track_payload(song_info, token, source))
                emitted += 1
            except Exception:
                continue
    return emitted


# ---------------------------------------------------------------------------
# playlist import
#   text / csv / json  -> entries
#   netease playlist   -> entries (public API, no login needed)
#   soda (qishui) link -> entries (best effort, share page is JS-rendered)
# then every entry is matched against musicdl sources to get a playable track
# ---------------------------------------------------------------------------
PLAYLISTS = {}
PL_LOCK = threading.Lock()
MATCH_CACHE = {}
CACHE_LOCK = threading.Lock()

BROWSER_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
NETEASE_HEADERS = {'User-Agent': BROWSER_UA, 'Referer': 'https://music.163.com/'}
NETEASE_LAST_ERR = ''      # why the last netease read came back empty (for the UI)

URL_RE = re.compile(r'https?://[^\s\'"<>，。]+')
# playlist?id= / playlist/123 / playlist_id= / m/playlist?id= / #/playlist?id=
NETEASE_ID_RE = re.compile(r'(?:playlist\?id=|playlist_id=|playlistid=|playlist/)(\d{4,})')
NETEASE_SHORT_HOSTS = ('163cn.tv', '163cn.link', '163cn.cn', '163cn.top', 'music.163.com')
# anything that looks like a netease share link, including the text around it
NETEASE_ANY_RE = re.compile(r'(163cn\.\w+|music\.163\.com|y\.music\.163\.com|'
                            r'(?:^|[^\d])playlist\?id=)(\S*)', re.I)
HEADER_WORDS = {'歌名', '歌曲', '曲名', '标题', '序号', '歌手', '艺人', '作者', '专辑',
                '时长', 'name', 'title', 'song', 'artist', 'author', 'album', 'singer'}
NOISE_RE = re.compile(r'^(共\s*\d+\s*首|歌单[:：]|播放列表|收藏|已选\s*\d+|总计)')


def _norm(text):
    '''Normalise a title/artist for fuzzy comparison.'''
    s = (text or '').lower()
    s = re.sub(r'[\(（\[【].*?[\)）\]】]', '', s)          # drop (Live) / （伴奏）
    s = re.sub(r'[\s\-_·.,，。!！?？\'"“”‘’&+/、~]', '', s)
    return s


def _sim(a, b):
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:
        # containment still has to pay for the extra words: "稻香" vs "稻香remix"
        return 0.92 * (min(len(a), len(b)) / max(len(a), len(b)))
    return difflib.SequenceMatcher(None, a, b).ratio()


VERSION_WORDS = ('remix', 'live', 'cover', '伴奏', '现场', '演唱会', 'dj', 'instrumental',
                 '纯音乐', '翻唱', '片段', '铃声', '试听',
                 # 中文/英文里常见的“换了个版本”说法，都不该当原版
                 '混音', '弹唱', '钢琴版', '慢摇', 'dj版', 'karaoke', 'acoustic',
                 'extended', 'instrumental version', '伴奏版', 'edit', '编辑', '重制')


def _parse_dur(text):
    m = re.match(r'^\s*(\d{1,2}):(\d{2})\s*$', str(text or ''))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


# ---------- outbound http (browser TLS fingerprint) ----------
# music.163.com / 163cn.tv drop the Python `requests` TLS fingerprint at the
# handshake (SSLEOFError: UNEXPECTED_EOF_WHILE_READING) from this server's
# datacenter egress — the same signature seen earlier on JD p.3.cn. A Chrome
# impersonation via curl_cffi gets past it; plain requests is only a fallback.
_CC_IMPERSONATE = 'chrome131'


def _http_get(url, headers=None, timeout=15, allow_redirects=True, cookies=None):
    '''GET with a Chrome TLS fingerprint, falling back to plain requests.

    Returns a requests-like response (has .status_code, .url, .text, .json()).
    Raises the last exception if both transports fail.
    cookies is a dict (e.g. {'MUSIC_U': ...}) or None; it is never logged.
    '''
    headers = dict(headers or {})
    last_err = None
    if _cc_requests is not None:
        try:
            return _cc_requests.get(url, headers=headers, cookies=cookies,
                                    timeout=timeout,
                                    impersonate=_CC_IMPERSONATE,
                                    allow_redirects=allow_redirects)
        except Exception as err:
            last_err = err
    try:
        return requests.get(url, headers=headers, cookies=cookies,
                            timeout=timeout,
                            allow_redirects=allow_redirects, verify=False)
    except Exception as err:
        raise last_err if last_err is not None else err


def _netease_account_status():
    '''Check your MUSIC_U against NetEase, without leaking the cookie.

    Returns {'configured', 'valid', 'vip', 'vip_type', 'nickname',
    'user_id', 'message', 'fingerprint'}; nickname / user_id come from
    NetEase itself, not from the cookie. A 301 / non-200 code means the
    cookie expired or was never a login cookie — re-copy MUSIC_U from
    music.163.com after logging in again.
    '''
    cookies = _netease_cookies()
    fp = _netease_cookie_fingerprint()
    base = {'configured': bool(cookies), 'valid': False, 'vip': False,
            'vip_type': None, 'nickname': None, 'user_id': None,
            'fingerprint': fp}
    if not cookies:
        return dict(base, message='未配置 NETEASE_MUSIC_U，网易云走默认共享 Cookie + 第三方解析')
    try:
        resp = _http_get('https://music.163.com/api/nuser/account/get',
                         headers=NETEASE_HEADERS, cookies=cookies, timeout=10)
        data = resp.json() if hasattr(resp, 'json') else {}
    except Exception as err:
        return dict(base, message=f'网易云账号接口请求失败：{type(err).__name__}')
    if not isinstance(data, dict) or data.get('code') != 200:
        code = data.get('code') if isinstance(data, dict) else None
        return dict(base, message=f'Cookie 已失效或未登录（网易云返回 code={code}），请重新登录 music.163.com 后复制新的 MUSIC_U')
    account = data.get('account') or {}
    profile = data.get('profile') or {}
    user_id = account.get('id') or profile.get('userId')
    # code 200 alone is not proof of login: NetEase answers 200 with an
    # empty account for an anonymous / bogus cookie too. Only a returned
    # user id means this MUSIC_U is a real login.
    if not user_id:
        return dict(base, message='Cookie 未登录（网易云没有返回账号），请重新登录 music.163.com 后复制新的 MUSIC_U')
    vip_type = account.get('vipType', profile.get('vipType'))
    try:
        vip_type = int(vip_type) if vip_type is not None else None
    except (TypeError, ValueError):
        vip_type = None
    # NetEase vipType: 0 = none. Any non-zero value is a paid tier
    # (11 is commonly 黑胶 VIP); do not hard-code a single value.
    return dict(base, valid=True, vip=bool(vip_type),
                vip_type=vip_type,
                nickname=profile.get('nickname') or account.get('userName'),
                user_id=user_id,
                message='已登录' + ('，VIP 有效' if vip_type else '，当前账号不是 VIP'))


# ---------- netease ----------
def _follow_short(url, tries=2):
    '''Resolve a 163cn.tv share short link to the final playlist URL.

    The share link answers 302 to `y.music.163.com/m/playlist?id=...`; that hop is
    occasionally flaky (CDN 302 without Location, proxy hiccup, rate limit), so we
    retry and also sniff the playlist id out of the HTML / redirect chain.
    Uses a Chrome TLS fingerprint (see _http_get): plain `requests` is dropped
    at the TLS handshake by music.163.com from this server's egress.
    Kept short on purpose: the whole import request must finish well inside
    the reverse-proxy timeout, otherwise the browser gets a 502.
    Returns (final_url_or_None, last_error_str_or_None).
    '''
    last_err = None
    for attempt in range(tries):
        try:
            resp = _http_get(url, headers=NETEASE_HEADERS, timeout=10,
                             allow_redirects=True)
            final = resp.url or url
            if NETEASE_ID_RE.search(final):
                return final, None
            # the landing page usually embeds the id somewhere
            m = NETEASE_ID_RE.search(resp.text or '')
            if m:
                return f'https://music.163.com/playlist?id={m.group(1)}', None
            # follow Location manually: some CDN edges skip the 302 body
            hops = 0
            nxt = resp.headers.get('Location')
            while nxt and hops < 5:
                if NETEASE_ID_RE.search(nxt):
                    return nxt if nxt.startswith('http') else 'https:' + nxt, None
                nxt = _http_get(nxt, headers=NETEASE_HEADERS, timeout=10,
                                allow_redirects=False).headers.get('Location')
                hops += 1
            last_err = f'短链跳转后没有歌单 ID（HTTP {resp.status_code}）'
        except Exception as err:
            last_err = f'{type(err).__name__}: {err}'
        if attempt < tries - 1:
            time.sleep(0.5 * (attempt + 1))
    return None, last_err


def _netease_from_id(pid):
    '''Return (playlist_name, [{'title','artist'}...]) for a netease id.

    v4.4: when NETEASE_MUSIC_U is set, the playlist detail calls carry your
    MUSIC_U, so private playlists / 「我喜欢的音乐」 can be read too.
    Without it the calls are anonymous, as before.
    '''
    global NETEASE_LAST_ERR
    NETEASE_LAST_ERR = ''
    name, entries = '', []
    _vip_cookies = _netease_cookies() or None
    try:
        detail = _http_get(f'https://music.163.com/api/v6/playlist/detail?id={pid}&n=1000',
                           headers=NETEASE_HEADERS, cookies=_vip_cookies,
                           timeout=15).json()
        code = detail.get('code')
        pl = detail.get('playlist') or {}
        if code not in (200, None):
            NETEASE_LAST_ERR = f'网易云接口返回 code={code}'
        elif not pl:
            NETEASE_LAST_ERR = '网易云没返回歌单内容（多半是私密歌单 / 「我喜欢的音乐」需要登录 cookie）'
        name = pl.get('name') or ''
        total = pl.get('trackCount') or 0
        inline = pl.get('tracks') or []
        for t in inline:
            entries.append({'title': t.get('name') or '',
                            'artist': '/'.join(a.get('name', '') for a in (t.get('ar') or [])),
                            'duration_ms': t.get('dt') or t.get('duration') or 0})
        if len(entries) < total:
            done = {t.get('id') for t in inline}
            ids = [t.get('id') for t in (pl.get('trackIds') or []) if t.get('id') not in done]
            for i in range(0, len(ids), 200):
                batch = ids[i:i + 200]
                payload = _http_get(
                    'https://music.163.com/api/song/detail?ids=' + json.dumps(batch),
                    headers=NETEASE_HEADERS, cookies=_vip_cookies,
                    timeout=15).json()
                for s in payload.get('songs') or []:
                    entries.append({'title': s.get('name') or '',
                                    'artist': '/'.join(a.get('name', '')
                                                       for a in (s.get('artists') or [])),
                                    'duration_ms': s.get('duration') or s.get('dt') or 0})
    except Exception as err:
        NETEASE_LAST_ERR = f'{type(err).__name__}: {err}'

    if not entries:                       # mirror fallback
        for host in ('https://api.injahow.cn/meting/?type=playlist&id=',
                     'https://api.i-meto.com/meting/api?server=netease&type=playlist&id='):
            try:
                arr = _http_get(host + str(pid), headers=NETEASE_HEADERS, timeout=15).json()
                for it in arr:
                    entries.append({'title': it.get('name') or it.get('title') or '',
                                    'artist': it.get('artist') or it.get('author') or ''})
                if entries:
                    break
            except Exception:
                continue
    return name or f'网易云歌单 {pid}', entries


# ---------- soda / douyin ----------
def _walk_pairs(node, out):
    if isinstance(node, dict):
        title = node.get('title') or node.get('song_name') or node.get('name')
        artist = node.get('artist') or node.get('author') or node.get('singer')
        if not artist and isinstance(node.get('artists'), list):
            artist = '/'.join(a.get('name', '') if isinstance(a, dict) else str(a)
                              for a in node['artists'])
        if isinstance(title, str) and title.strip() and isinstance(artist, str):
            if title.strip() and artist.strip():
                out.append({'title': title.strip(), 'artist': artist.strip()})
        for v in node.values():
            _walk_pairs(v, out)
    elif isinstance(node, list):
        for v in node:
            _walk_pairs(v, out)


def _soda_from_url(url):
    '''Best effort: the share page is a JS app, so look for embedded JSON state.'''
    html = requests.get(url, headers={'User-Agent': BROWSER_UA}, timeout=20).text
    blobs = []
    m = re.search(r'<script[^>]+id="RENDER_DATA"[^>]*>(.*?)</script>', html, re.S)
    if m:
        blobs.append(unquote(m.group(1)))
    for pat in (r'window\._SSR_DATA\s*=\s*(\{.*?\})\s*;?\s*</script>',
                r'__INITIAL_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script>',
                r'_ROUTER_DATA\s*=\s*(\{.*?\})\s*;?\s*</script>'):
        mm = re.search(pat, html, re.S)
        if mm:
            blobs.append(mm.group(1))
    entries = []
    for blob in blobs:
        try:
            found = []
            _walk_pairs(json.loads(blob), found)
            entries.extend(found)
        except Exception:
            continue
    # dedup, keep order
    seen, uniq = set(), []
    for e in entries:
        k = (_norm(e['title']), _norm(e['artist']))
        if k in seen:
            continue
        seen.add(k)
        uniq.append(e)
    title = None
    mt = re.search(r'<title>(.*?)</title>', html, re.S)
    if mt:
        title = re.sub(r'\s*[-|｜].*$', '', mt.group(1)).strip()
    return title or '汽水音乐歌单', uniq


# ---------- text / csv / json ----------
SPLITTERS = ('\t', ' - ', ' – ', ' — ', '｜', '|')


def _split_line(line):
    s = line.strip().strip('"\'')
    s = re.sub(r'^\s*\d{1,3}\s*[.、)．]\s*', '', s)
    s = s.strip()
    m = re.match(r'^《(.+?)》\s*[-–—]?\s*(.*)$', s)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    for sep in SPLITTERS:
        if sep in s:
            a, b = s.split(sep, 1)
            return a.strip(), b.strip()
    if s.count(',') == 1:
        a, b = s.split(',', 1)
        if len(a) < 80 and len(b) < 80:
            return a.strip(), b.strip()
    if s.count('，') == 1:
        a, b = s.split('，', 1)
        if len(a) < 80 and len(b) < 80:
            return a.strip(), b.strip()
    return s, ''


def _parse_table(lines):
    first = lines[0]
    delim = '\t' if '\t' in first else (',' if ',' in first else ('，' if '，' in first else None))
    if not delim:
        return None
    cols = [c.strip().strip('"').lower() for c in first.split(delim)]
    ti = next((i for i, c in enumerate(cols) if c in
               ('歌名', '歌曲', '曲名', '标题', 'name', 'title', 'song', 'song_name')), None)
    ai = next((i for i, c in enumerate(cols) if c in
               ('歌手', '艺人', '作者', 'artist', 'author', 'singer', 'artists')), None)
    if ti is None:
        return None
    out = []
    for line in lines[1:]:
        parts = [p.strip().strip('"') for p in line.split(delim)]
        if len(parts) <= ti or not parts[ti]:
            continue
        out.append({'title': parts[ti],
                    'artist': parts[ai] if ai is not None and len(parts) > ai else ''})
    return out


def _parse_json(raw):
    try:
        data = json.loads(raw)
    except Exception:
        return None
    if isinstance(data, dict):
        for key in ('songs', 'tracks', 'data', 'playlist', 'list', 'items'):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            data = [data]
    if not isinstance(data, list):
        return None
    out = []
    for it in data:
        if isinstance(it, str):
            t, a = _split_line(it)
            out.append({'title': t, 'artist': a})
        elif isinstance(it, dict):
            title = it.get('name') or it.get('title') or it.get('song_name') or it.get('songName')
            artist = it.get('artist') or it.get('author') or it.get('singer')
            if not artist and isinstance(it.get('artists'), list):
                artist = '/'.join(a.get('name', '') if isinstance(a, dict) else str(a)
                                  for a in it['artists'])
            if not artist and isinstance(it.get('ar'), list):
                artist = '/'.join(a.get('name', '') for a in it['ar'] if isinstance(a, dict))
            if isinstance(title, str) and title.strip():
                out.append({'title': title.strip(),
                            'artist': artist.strip() if isinstance(artist, str) else ''})
    return out


def _qq_from_id(pid):
    '''QQ Music playlist via public API.'''
    try:
        r = _http_get(f'https://c.y.qq.com/qzone/fcg-bin/fcg_ucc_getcdinfo_byids_cp.fcg?type=1&json=1&utf8=1&onlysong=0&new_format=1&disstid={pid}&format=json',
                      headers={'User-Agent': BROWSER_UA, 'Referer': 'https://y.qq.com/'}, timeout=15).json()
        cd = (r.get('cdlist') or [{}])[0]
        entries = []
        for t in cd.get('songlist') or []:
            entries.append({'title': t.get('name') or t.get('songname') or '',
                            'artist': '/'.join(a.get('name','') for a in (t.get('singer') or [])),
                            'duration_ms': (t.get('interval') or 0) * 1000})
        return cd.get('dissname') or 'QQ音乐歌单', [e for e in entries if e['title']]
    except Exception:
        return 'QQ音乐歌单', []

def _kugou_from_url(url):
    '''Kugou share page: scrape embedded song names (best effort).'''
    try:
        html = _http_get(url, headers={'User-Agent': BROWSER_UA}, timeout=15).text
        pairs = re.findall(r'"FileName":"([^"]+)"', html)
        entries = []
        for fn in pairs:
            if ' - ' in fn:
                artist, title = fn.split(' - ', 1)
                entries.append({'title': title.strip(), 'artist': artist.strip()})
        return '酷狗歌单', entries
    except Exception:
        return '酷狗歌单', []

def parse_playlist_input(raw):
    raw = (raw or '').strip()
    if not raw:
        raise ValueError('内容为空')

    urls = URL_RE.findall(raw)
    if urls:
        for url in urls:
            if ('music.163.com' in url or '163cn' in url
                    or 'y.music.163.com' in url or '163cn.link' in url):
                target, short_err = url, None
                if '163cn' in url or not NETEASE_ID_RE.search(url):
                    target, short_err = _follow_short(url)
                    if not target:
                        raise ValueError(
                            '网易云分享短链打不开（%s）。可以改用歌单页面的完整地址，'
                            '或把歌单内容直接粘贴进来。' % (short_err or '未知原因'))
                m = NETEASE_ID_RE.search(target) or NETEASE_ID_RE.search(url)
                if not m:
                    raise ValueError('这个链接里没有歌单 ID：%s —— '
                                     '若是「单曲」分享，请改成歌单页面地址。' % target[:90])
                name, entries = _netease_from_id(m.group(1))
                if not entries:
                    raise ValueError('歌单读取失败：' +
                                     (NETEASE_LAST_ERR or '歌单已删除或接口限流，稍后再试'))
                return {'name': name, 'kind': 'netease', 'entries': entries}
            if 'y.qq.com' in url or 'qq.com' in url:
                m = re.search(r'(?:id=|playlist/)(\d{5,})', url)
                if not m:
                    raise ValueError('QQ音乐链接里没有歌单 ID')
                name, entries = _qq_from_id(m.group(1))
                if not entries:
                    raise ValueError('QQ音乐歌单读取失败，可能是私密歌单')
                return {'name': name, 'kind': 'qq', 'entries': entries}
            if 'kugou.com' in url:
                name, entries = _kugou_from_url(url)
                if not entries:
                    raise ValueError('酷狗歌单读取失败，请把曲目文本粘贴进来')
                return {'name': name, 'kind': 'kugou', 'entries': entries}
            if 'qishui' in url or 'douyin.com' in url:
                try:
                    name, entries = _soda_from_url(url)
                except Exception as err:
                    raise ValueError(f'汽水链接打开失败（{err}），请改粘贴文本')
                if not entries:
                    raise ValueError('这个汽水/抖音链接是前端渲染的，抓不到曲目。'
                                     '请把歌单导出为文本，或从 App「分享文本」复制后粘贴进来')
                return {'name': name, 'kind': 'soda', 'entries': entries}
        raise ValueError('链接不是网易云/QQ/酷狗/汽水歌单，请直接粘贴曲目文本')

    # bare playlist id (用户有时只复制到数字)
    if re.fullmatch(r'\d{6,14}', raw):
        name, entries = _netease_from_id(raw)
        if entries:
            return {'name': name, 'kind': 'netease', 'entries': entries}

    if raw[0] in '[{':
        parsed = _parse_json(raw)
        if parsed:
            return {'name': '导入的歌单', 'kind': 'json', 'entries': parsed}

    lines = [l for l in raw.splitlines() if l.strip()]
    lines = [l for l in lines if not NOISE_RE.match(l.strip())]
    if not lines:
        raise ValueError('没有解析出任何曲目')

    table = _parse_table(lines)
    if table:
        return {'name': '导入的歌单', 'kind': 'table', 'entries': table}

    entries = []
    for line in lines:
        stripped = line.strip()
        if stripped.lower() in HEADER_WORDS:
            continue
        title, artist = _split_line(stripped)
        if title:
            entries.append({'title': title, 'artist': artist})
    return {'name': '导入的歌单', 'kind': 'text', 'entries': entries}


# ---------- matching ----------
def _score_entry(entry, song):
    '''0..1 confidence that `song` is really the track the playlist entry asked for.'''
    title = getattr(song, 'song_name', '') or ''
    singers = getattr(song, 'singers', '') or ''
    title_sim = max(_sim(entry['title'], title),
                    _sim(entry['title'], str(title).split(' - ')[0]))

    artist_sim = 0.0
    if entry.get('artist'):
        artist_sim = _sim(entry['artist'], singers)
        for part in re.split(r'[/,&、,;；]', entry['artist']):
            if part.strip():
                artist_sim = max(artist_sim, _sim(part, singers))

    if entry.get('artist'):
        if artist_sim < 0.45:
            # wrong singer: never accept it on title alone (that is how covers win)
            score = title_sim * 0.55
        else:
            score = 0.58 * title_sim + 0.42 * artist_sim
    else:
        score = title_sim

    # a version tag the user never asked for (remix / live / 伴奏 …) is a red flag.
    # NOTE: check the raw text — _norm() strips bracketed text, which is exactly
    # where "(Live)" / "(Remix版)" live.
    asked_raw = str(entry['title']).lower()
    title_raw = str(title).lower()
    if not any(w in asked_raw for w in VERSION_WORDS):
        if any(w in title_raw for w in VERSION_WORDS):
            # still usable, but ranked below the plain recording and flagged in the UI
            score *= 0.85

    # duration is the cheapest way to tell the real recording from a cover
    ms = entry.get('duration_ms')
    if ms:
        dur = _parse_dur(getattr(song, 'duration', ''))
        if dur:
            diff = abs(dur - ms / 1000.0)
            if diff <= 3:
                score += 0.12
            elif diff <= 8:
                score += 0.03
            elif diff > 20:
                score *= 0.75
    return min(score, 1.12)


LOSSLESS_EXTS = {'flac', 'wav', 'ape', 'alac'}


def _is_lossless(song):
    '''True for lossless audio (FLAC/WAV/APE/ALAC). Victor asked for normal
    quality: these are only the fallback when no standard-quality match
    exists, and they are never cached.'''
    return str(getattr(song, 'ext', '')).lower().lstrip('.') in LOSSLESS_EXTS


def _search_source_once(source, keyword, entry, budget):
    """One source, one bounded attempt: score results as they arrive.
    Returns the best full / lossless / preview candidates seen in budget."""
    t0 = time.time()
    best = best_lq = best_pv = None
    best_score = best_lq_score = best_pv_score = 0.0
    try:
        client = MANAGER.client(source)
        urls = client._constructsearchurls(keyword=keyword, rule={}, request_overrides={})
        if urls:
            bucket = []
            worker = threading.Thread(
                target=_safe_search,
                args=(client, keyword, urls[0], bucket, _NullProgress()),
                daemon=True)
            worker.start()
            while time.time() - t0 < budget:
                for song in list(bucket):
                    score = _score_entry(entry, song)
                    if _is_preview(song):
                        if score > best_pv_score:
                            best_pv_score, best_pv = score, (song, source)
                    elif _is_lossless(song):
                        if score > best_lq_score:
                            best_lq_score, best_lq = score, (song, source)
                    elif score > best_score:
                        best_score, best = score, (song, source)
                if best_score >= 0.95 or not worker.is_alive():
                    break
                time.sleep(0.25)
    except Exception:
        pass
    elapsed = time.time() - t0
    _health_record(source, elapsed, best_score >= 0.75 or best_lq_score >= 0.75)
    return {'best': best, 'best_score': best_score,
            'best_lq': best_lq, 'best_lq_score': best_lq_score,
            'best_pv': best_pv, 'best_pv_score': best_pv_score,
            'elapsed': elapsed}


def _match_entry(entry, sources, per_source_timeout=15.0, playlist=None,
                 use_library=True, global_timeout=None, use_cache=True, min_score=0.75):
    """Match one playlist entry against the sources — in PARALLEL (v4.3).

    v4.2 tried sources one after another, each burning up to 15s: a
    preview clip that had to be healed cost 4 x ~12s = ~50s of blocking,
    which is also why the InstaBox proxy (~21s) cut the request off.
    Now every candidate source runs at once and the first confident full
    match (score >= 0.95) wins immediately; the wall clock is the fastest
    source, not the sum. Budgets come from _source_budget (region + live
    health), so a hanging source can no longer hold the whole match
    hostage. The local library is still checked first, and a library hit
    that is only a preview clip is still NOT a match — it stays the
    last-resort fallback while the network race looks for a full one.
    Successful matches are saved to the library."""
    key = (_norm(entry['title']), _norm(entry.get('artist', '')),
           int(entry.get('duration_ms') or 0))
    with CACHE_LOCK:
        if use_cache and key in MATCH_CACHE:
            return MATCH_CACHE[key]

    lib_preview = None
    if use_library:
        try:
            row = _library.find_track(entry['title'], entry.get('artist', ''),
                                      int(entry.get('duration_ms') or 0))
            if row:
                song = _library.rebuild_song(row)
                if song is not None and getattr(song, 'download_url', None):
                    if _is_preview(song) or _is_lossless(song):
                        lib_preview = (song, row['source'] or sources[0])
                    else:
                        return (song, row['source'] or sources[0])
        except Exception:
            pass

    keyword = f"{entry['title']} {entry.get('artist', '')}".strip()
    region = _client_region()
    ordered = _auto_sources(sources)
    budgets = {s: min(per_source_timeout, _source_budget(s, region))
               for s in ordered}
    deadline = time.time() + (global_timeout or max(budgets.values()))

    from concurrent.futures import ThreadPoolExecutor
    executor = ThreadPoolExecutor(max_workers=len(ordered))
    futs = {executor.submit(_search_source_once, s, keyword, entry, budgets[s]): s
            for s in ordered}
    pending = set(futs)
    best = best_lq = best_pv = None
    best_score = best_lq_score = best_pv_score = 0.0
    while pending and time.time() < deadline:
        for fut in list(pending):
            if not fut.done():
                continue
            pending.discard(fut)
            try:
                r = fut.result()
            except Exception:
                continue
            if r['best_score'] > best_score:
                best_score, best = r['best_score'], r['best']
            if r['best_lq_score'] > best_lq_score:
                best_lq_score, best_lq = r['best_lq_score'], r['best_lq']
            if r['best_pv_score'] > best_pv_score:
                best_pv_score, best_pv = r['best_pv_score'], r['best_pv']
            if best_score >= 0.95:
                pending.clear()
                break
        if pending:
            time.sleep(0.2)
    executor.shutdown(wait=False, cancel_futures=True)

    # normal quality first; a lossless match is only the fallback when no
    # standard-quality version was found anywhere
    if best_score < min_score and best_lq_score >= min_score:
        best, best_score = best_lq, best_lq_score
    if best_score >= min_score:
        with CACHE_LOCK:
            MATCH_CACHE[key] = best
        try:
            _library.save_track(best[0], best[1], playlist=playlist)
        except Exception:
            traceback.print_exc()
        return best
    # v5.5: preview-only matches are blocked, not returned as a fallback.
    return None


def _resolve_stream(job):
    '''Yield SSE messages, one `item` event per playlist entry, as they resolve.'''
    entries = job['entries']
    sources = job['sources']
    total = len(entries)
    matched = 0
    by_index = {e['index']: e for e in entries}

    yield 'event: start\ndata: ' + json.dumps({'total': total}, ensure_ascii=False) + '\n\n'

    # resume: replay library hits first, before any network search, so a
    # re-run starts at the saved progress (e.g. 47 / 295) instead of 0,
    # and the stored matched count never regresses while the job re-runs.
    pre_hit = {}
    pre_preview = {}
    for e in entries:
        try:
            row = _library.find_track(e['title'], e.get('artist', ''),
                                      int(e.get('duration_ms') or 0))
            song = _library.rebuild_song(row) if row else None
        except Exception:
            row, song = None, None
        if song is not None and getattr(song, 'download_url', None):
            # a library preview is not replayed at once: it goes through
            # _match_entry like any other entry, so a full recording can
            # replace it; it is only the fallback if nothing better is found
            if _is_preview(song) or _is_lossless(song):
                pre_preview[e['index']] = (song, (row or {}).get('source') or sources[0])
            elif (row or {}).get('source') in sources:
                pre_hit[e['index']] = (song, (row or {}).get('source') or sources[0])
            # v6.9: library hits from blocked aggregators (JBSou etc.)
            # carry dead links; send them through network matching again.
    for index in sorted(pre_hit):
        song, source = pre_hit[index]
        token = REGISTRY.add(song, source)
        matched += 1
        payload = {'index': index, 'status': 'matched', 'matched': matched,
                   'total': total, 'track': _track_payload(song, token)}
        asked_raw = str(by_index[index]['title']).lower()
        title_raw = str(getattr(song, 'song_name', '')).lower()
        approx = (not any(w in asked_raw for w in VERSION_WORDS) and
                  any(w in title_raw for w in VERSION_WORDS))
        payload['approx'] = approx
        payload['track']['approx'] = approx
        payload['preview_only'] = bool(payload['track'].get('preview_only'))
        yield 'event: item\ndata: ' + json.dumps(payload, ensure_ascii=False) + '\n\n'
    if matched and job.get('playlist_id'):
        try:
            _library.update_playlist_matched(job['playlist_id'], matched)
        except Exception:
            pass

    from concurrent.futures import ThreadPoolExecutor, as_completed
    last_beat = time.time()
    done_count = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(_match_entry, e, sources, playlist=job.get('name')): e['index'] for e in entries if e['index'] not in pre_hit}
        pending = set(futures)
        while pending:
            # heartbeat so the UI never sits at "匹配中 0 / N" with no sign of
            # life while a slow source is being worked through
            for fut in list(pending):
                if fut.done():
                    pending.discard(fut)
                    done_count += 1
                    index = futures[fut]
                    try:
                        hit = fut.result()
                    except Exception:
                        hit = None
                    if hit:
                        song, source = hit
                        token = REGISTRY.add(song, source)
                        matched += 1
                        payload = {'index': index, 'status': 'matched', 'matched': matched,
                                   'total': total, 'track': _track_payload(song, token)}
                        # flag results that are obviously a different version of the song
                        asked_raw = str(by_index[index]['title']).lower()
                        title_raw = str(getattr(song, 'song_name', '')).lower()
                        approx = (not any(w in asked_raw for w in VERSION_WORDS) and
                                  any(w in title_raw for w in VERSION_WORDS))
                        payload['approx'] = approx
                        payload['track']['approx'] = approx
                        payload['preview_only'] = bool(payload['track'].get('preview_only'))
                    elif index in pre_preview:
                        # v5.5: library preview clips are blocked; report a
                        # miss instead of replaying an incomplete track.
                        payload = {'index': index, 'status': 'miss', 'matched': matched, 'total': total}
                    else:
                        payload = {'index': index, 'status': 'miss', 'matched': matched, 'total': total}
                    yield 'event: item\ndata: ' + json.dumps(payload, ensure_ascii=False) + '\n\n'
                    last_beat = time.time()
                    if job.get('playlist_id'):
                        try:
                            _library.update_playlist_matched(
                                job['playlist_id'], matched)
                        except Exception:
                            pass
            if job.get('cancel'):
                break
            if pending and time.time() - last_beat > 5:
                yield ('event: progress\ndata: ' +
                       json.dumps({'matched': matched, 'total': total,
                                   'done': done_count}, ensure_ascii=False) + '\n\n')
                last_beat = time.time()
            if pending:
                time.sleep(0.2)

    yield 'event: done\ndata: ' + json.dumps({'matched': matched, 'total': total},
                                             ensure_ascii=False) + '\n\n'


# ---------------------------------------------------------------------------
# downloads: chunked, with live progress, using the musicdl-resolved URL
# ---------------------------------------------------------------------------
DOWNLOADS = {}
DL_LOCK = threading.Lock()


def _safe_name(name):
    name = re.sub(r'[\\/:*?"<>|]', '_', name or 'track').strip()
    return name[:120] or 'track'


def run_download(download_id, token):
    entry = REGISTRY.get(token)
    if not entry:
        _set_dl(download_id, status='error', message='曲目已过期，请重新搜索')
        return
    song = entry['song_info']
    url = getattr(song, 'download_url', None)
    if not isinstance(url, str) or not url.startswith('http'):
        _set_dl(download_id, status='error', message='该曲目没有可用的下载地址')
        return

    source = entry['source']
    sub = os.path.join(DOWNLOAD_DIR, SUPPORTED_SOURCES.get(source, {}).get('short', source))
    os.makedirs(sub, exist_ok=True)
    ext = (str(song.ext) or 'mp3').lstrip('.')
    fname = f"{_safe_name(str(song.song_name))} - {_safe_name(str(song.singers))}.{ext}"
    path = os.path.join(sub, fname)

    resp = None
    try:
        resp = _upstream_get(url, headers=entry['headers'], cookies=entry['cookies'],
                           stream=True, timeout=(10, 30))
        # v4.2: curl_cffi Response has no context-manager protocol, so the
        # old `with _upstream_get(...) as resp:` failed instantly whenever
        # the curl_cffi path succeeded. Plain assignment + explicit close.
        resp.raise_for_status()
        total = int(float(resp.headers.get('Content-Length', 0) or 0))
        if total <= 0:
            total = int(getattr(song, 'file_size_bytes', 0) or 0)
        _set_dl(download_id, status='downloading', total=total, downloaded=0,
                name=fname, path=path)
        done = 0
        last = time.time()
        last_bytes = 0
        tmp = path + '.part'
        with open(tmp, 'wb') as fp:
            for chunk in resp.iter_content(chunk_size=256 * 1024):
                if not chunk:
                    continue
                fp.write(chunk)
                done += len(chunk)
                now = time.time()
                if now - last >= 0.25:
                    speed = (done - last_bytes) / (now - last)
                    _set_dl(download_id, downloaded=done, total=total, speed=speed)
                    last, last_bytes = now, done
        os.replace(tmp, path)
        _set_dl(download_id, status='done', downloaded=done,
                total=total or done, speed=0, name=fname, path=path)
    except Exception as err:
        _set_dl(download_id, status='error', message=str(err))
    finally:
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass


def _set_dl(download_id, **fields):
    with DL_LOCK:
        rec = DOWNLOADS.setdefault(download_id, {})
        rec.update(fields)
        rec['updated'] = time.time()


def _get_dl(download_id):
    with DL_LOCK:
        return dict(DOWNLOADS.get(download_id, {}))


# ---------------------------------------------------------------------------
# auth: HTTP Basic Auth + cookie session
# iOS Safari does not reliably attach Basic Auth credentials to EventSource,
# <audio> and <img> subresource requests, so after the first Basic-Auth
# request the server also sets a session cookie; later requests (SSE streams,
# audio proxy, covers) authenticate with that cookie instead. The cookie is
# an HMAC of the username keyed by a hash of the AUTH_USERS list itself, so
# it cannot be forged without knowing a valid password. Passwords are NOT
# changed by this file: AUTH_USERS still comes from the environment.
# ---------------------------------------------------------------------------
def _auth_users():
    users = {}
    for pair in (os.environ.get('AUTH_USERS') or '').split(','):
        if ':' in pair:
            u, p = pair.split(':', 1)
            if u:
                users[u.strip()] = p
    return users


USERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'users.json')

def _registered_users():
    try:
        with open(USERS_FILE, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}

def _save_registered(users):
    os.makedirs(os.path.dirname(USERS_FILE), exist_ok=True)
    with open(USERS_FILE, 'w', encoding='utf-8') as f:
        json.dump(users, f, ensure_ascii=False)

def _hash_pw(password, salt=None):
    salt = salt or secrets.token_hex(16)
    h = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()
    return salt, h

def _check_registered(username, password):
    rec = _registered_users().get(username)
    if not rec:
        return False
    _, h = _hash_pw(password, rec['salt'])
    return secrets.compare_digest(h, rec['hash'])

def _is_admin(user):
    admins = [a.strip() for a in (os.environ.get('ADMIN_USERS') or 'test01').split(',') if a.strip()]
    return user in admins

def _auth_secret():
    return hashlib.sha256((os.environ.get('AUTH_USERS') or '').encode()).digest()


def _cookie_for(username):
    sig = hmac.new(_auth_secret(), username.encode(), hashlib.sha256).hexdigest()[:32]
    return f'{username}.{sig}'


def _cookie_user(cookie):
    try:
        username, sig = cookie.split('.', 1)
    except ValueError:
        return None
    if not secrets.compare_digest(sig, _cookie_for(username).split('.', 1)[1]):
        return None
    return username if username in _auth_users() or username in _registered_users() else None


# ---------------------------------------------------------------------------
# Flask app + routes
# ---------------------------------------------------------------------------
app = Flask(__name__, static_folder=None)
requests.packages.urllib3.disable_warnings()


# v4.1: form login page (static/login.html) instead of the browser's
# native Basic-Auth popup. The native popup has no login button and looks
# broken on mobile, so unauthenticated HTML navigation is redirected to
# /login and unauthenticated API calls get a plain JSON 401 — never a
# WWW-Authenticate header, which is what triggers the native dialog.
# Basic Auth itself is kept as a fallback (curl / old sessions), and the
# form login issues the same st_auth cookie. Passwords still come only
# from the AUTH_USERS environment variable; nothing is hardcoded here.
_LOGIN_OPEN_PATHS = {'/login', '/api/login', '/api/logout', '/logout', '/api/version', '/api/register', '/api/captcha', '/api/turnstile-sitekey'}


def _is_logged_in():
    users = _auth_users()
    if not users:
        return True
    auth = request.authorization
    if auth and auth.type == 'basic' and auth.username in users and \
            secrets.compare_digest(auth.password or '', users[auth.username]):
        request._auth_user = auth.username
        request._auth_via_basic = True
        return True
    cookie_user = _cookie_user(request.cookies.get('st_auth', ''))
    if cookie_user:
        request._auth_user = cookie_user
        request._auth_via_basic = False
        return True
    return False


@app.before_request
def _require_auth():
    request._timing_t0 = time.time()
    # v6.7: force HTTPS. On plain HTTP Safari showed "不安全" and the
    # login cookie did not stick, looping back to the login page.
    if (request.headers.get('X-Forwarded-Proto') == 'http'
            and request.method == 'GET'
            and request.remote_addr not in ('127.0.0.1', '::1')):
        return redirect('https://' + request.host + request.full_path.rstrip('?'), code=301)
    # healthcheck runs on loopback without credentials
    if request.remote_addr in ('127.0.0.1', '::1'):
        return None
    if request.path in _LOGIN_OPEN_PATHS:
        return None
    if _is_logged_in():
        return None
    # browser navigating to a page: send it to the login page
    wants_html = request.path == '/' or request.path.endswith('.html') or \
        'text/html' in (request.headers.get('Accept') or '')
    if wants_html:
        nxt = request.path
        if request.query_string:
            nxt += '?' + request.query_string.decode('utf-8', 'replace')
        return redirect(f'/login?next={quote(nxt, safe="/:?&=%")}')
    return jsonify({'error': '未登录，请先登录'}), 401


def _set_auth_cookie(resp, username):
    resp.set_cookie('st_auth', _cookie_for(username),
                    max_age=30 * 24 * 3600, httponly=True, samesite='Lax', path='/')
    return resp


@app.route('/api/version')
def api_version():
    return jsonify({'version': VERSION})


@app.route('/login')
def login_page():
    if not _auth_users():
        return redirect('/')
    if _is_logged_in():
        nxt = (request.args.get('next') or '/').strip() or '/'
        if not nxt.startswith('/'):
            nxt = '/'
        return redirect(nxt)
    # 版本号从代码常量注入，不在 HTML 里写死
    with open(os.path.join(STATIC_DIR, 'login.html'), encoding='utf-8') as f:
        html = f.read().replace('__VERSION__', f'v{VERSION}')
    return Response(html, mimetype='text/html; charset=utf-8')


@app.route('/api/login', methods=['POST'])
def api_login():
    data = request.get_json(silent=True) or {}
    username = (data.get('username') or '').strip()
    password = data.get('password') or ''
    users = _auth_users()
    if (username in users and secrets.compare_digest(password, users[username])) or _check_registered(username, password):
        resp = jsonify({'ok': True, 'user': username})
        return _set_auth_cookie(resp, username)
    return jsonify({'error': '用户名或密码不对，请重新输入'}), 401


_CAPTCHAS = {}
INVITES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'invites.json')

def _invites():
    try:
        with open(INVITES_FILE, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}

def _save_invites(invites):
    os.makedirs(os.path.dirname(INVITES_FILE), exist_ok=True)
    with open(INVITES_FILE, 'w', encoding='utf-8') as f:
        json.dump(invites, f, ensure_ascii=False)

@app.route('/api/invite/create', methods=['POST'])
def api_invite_create():
    user = _current_user()
    invites = _invites()
    regen = (request.get_json(silent=True) or {}).get('regenerate')
    for code, rec in list(invites.items()):
        if rec.get('created_by') == user and not rec.get('used_by'):
            if not regen:
                return jsonify({'code': code})
            del invites[code]
    code = secrets.token_hex(4)
    invites[code] = {'created_by': user, 'used_by': None}
    _save_invites(invites)
    return jsonify({'code': code})

@app.route('/api/captcha')
def api_captcha():
    a, b = secrets.randbelow(9) + 1, secrets.randbelow(9) + 1
    token = secrets.token_hex(8)
    _CAPTCHAS[token] = a + b
    return jsonify({'token': token, 'question': f'{a} + {b} = ?'})

@app.route('/api/turnstile-sitekey')
def api_turnstile_sitekey():
    return jsonify({'sitekey': os.environ.get('TURNSTILE_SITE_KEY', '')})

@app.route('/api/register', methods=['POST'])
def api_register():
    data = request.get_json(silent=True) or {}
    username = (data.get('username') or '').strip()
    password = data.get('password') or '123456'
    if not username or len(username) > 32 or '.' in username:
        return jsonify({'error': '用户名不合法'}), 400
    code = str(data.get('invite_code') or '').strip()
    invites = _invites()
    rec = invites.get(code)
    if not rec or rec.get('used_by'):
        return jsonify({'error': '邀请码无效或已使用'}), 403
    if _CAPTCHAS.pop(data.get('captcha_token'), None) != data.get('captcha_answer'):
        return jsonify({'error': '验证码不对'}), 400
    secret = os.environ.get('TURNSTILE_SECRET_KEY', '')
    if secret:
        try:
            r = requests.post('https://challenges.cloudflare.com/turnstile/v0/siteverify',
                              data={'secret': secret, 'response': data.get('turnstile_token', '')},
                              timeout=10).json()
            if not r.get('success'):
                return jsonify({'error': '真人验证未通过'}), 400
        except Exception:
            return jsonify({'error': '真人验证未通过'}), 400
    users = _registered_users()
    if username in users or username in _auth_users():
        return jsonify({'error': '用户名已存在'}), 409
    salt, h = _hash_pw(password)
    users[username] = {'salt': salt, 'hash': h}
    _save_registered(users)
    invites[code]['used_by'] = username
    _save_invites(invites)
    resp = jsonify({'ok': True, 'user': username})
    return _set_auth_cookie(resp, username)


@app.route('/api/me')
def api_me():
    user = _current_user()
    rec = _registered_users().get(user, {})
    return jsonify({'user': user, 'nickname': rec.get('nickname') or user,
                    'admin': _is_admin(user)})

@app.route('/api/profile', methods=['POST'])
def api_profile():
    user = _current_user()
    data = request.get_json(silent=True) or {}
    users = _registered_users()
    rec = users.setdefault(user, {})
    if data.get('nickname'):
        rec['nickname'] = str(data['nickname'])[:32]
    if data.get('password'):
        rec['salt'], rec['hash'] = _hash_pw(str(data['password']))
    _save_registered(users)
    return jsonify({'ok': True})

@app.route('/api/admin/users')
def api_admin_users():
    if not _is_admin(_current_user()):
        return jsonify({'error': '无权限'}), 403
    users = _registered_users()
    beta = [{'user': u, 'nickname': u} for u in _auth_users() if not _is_admin(u)]
    return jsonify({'users': [{'user': u, 'nickname': r.get('nickname') or u}
                               for u, r in users.items()] + beta,
                    'admins': [a for a in _auth_users() if _is_admin(a)]})

@app.route('/api/admin/users/<username>', methods=['DELETE'])
def api_admin_delete(username):
    if not _is_admin(_current_user()):
        return jsonify({'error': '无权限'}), 403
    users = _registered_users()
    users.pop(username, None)
    _save_registered(users)
    return jsonify({'ok': True})


@app.route('/api/admin/reset', methods=['POST'])
def api_admin_reset():
    if not _is_admin(_current_user()):
        return jsonify({'error': '无权限'}), 403
    username = (request.get_json(silent=True) or {}).get('user', '')
    users = _registered_users()
    if username not in users:
        return jsonify({'error': '用户不存在'}), 404
    users[username]['salt'], users[username]['hash'] = _hash_pw('123456')
    _save_registered(users)
    return jsonify({'ok': True})


@app.route('/api/password', methods=['POST'])
def api_password():
    user = _current_user()
    data = request.get_json(silent=True) or {}
    old, new = data.get('old') or '', data.get('new') or ''
    if len(new) < 6:
        return jsonify({'error': '新密码至少 6 位'}), 400
    env_users = _auth_users()
    ok = (user in env_users and secrets.compare_digest(old, env_users[user])) or _check_registered(user, old)
    if not ok:
        return jsonify({'error': '当前密码不对'}), 401
    users = _registered_users()
    rec = users.setdefault(user, {})
    rec['salt'], rec['hash'] = _hash_pw(new)
    _save_registered(users)
    return jsonify({'ok': True})


@app.route('/api/logout', methods=['POST'])
def api_logout():
    resp = jsonify({'ok': True})
    resp.delete_cookie('st_auth', path='/')
    return resp


@app.route('/logout')
def logout_page():
    resp = redirect('/login')
    resp.delete_cookie('st_auth', path='/')
    return resp


@app.after_request
def _issue_auth_cookie(resp):
    try:
        elapsed = time.time() - getattr(request, '_timing_t0', time.time())
        path = re.sub(r'/(stream|cover|lyric)/[^/]+', r'/\1/<token>', request.path)
        if path.startswith('/api/') or elapsed > 1:
            _timing_log(f'http {request.method} {path} status={resp.status_code} handler_sec={elapsed:.2f} range={request.headers.get("Range") or "-"}')
    except Exception:
        pass
    # hand the browser a session cookie on its first Basic-Auth request, so
    # EventSource / <audio> / <img> keep working without re-sending Basic Auth
    if getattr(request, '_auth_via_basic', False) and request.remote_addr not in ('127.0.0.1', '::1'):
        resp.set_cookie('st_auth', _cookie_for(request._auth_user),
                        max_age=30 * 24 * 3600, httponly=True, samesite='Lax', path='/')
    # v7.5: gzip text responses; hard refresh pulls ~99KB of html/css/js
    # through the tunnel uncompressed otherwise (~25KB gzipped).
    try:
        if ('gzip' in (request.headers.get('Accept-Encoding') or '')
                and resp.status_code == 200 and not resp.direct_passthrough
                and (resp.content_type or '').split(';')[0] in (
                    'text/html', 'text/css', 'application/javascript',
                    'text/javascript', 'application/json')
                and 'Content-Encoding' not in resp.headers):
            data = resp.get_data()
            if len(data) > 1024:
                import gzip as _gzip
                resp.set_data(_gzip.compress(data, compresslevel=6))
                resp.headers['Content-Encoding'] = 'gzip'
                resp.headers['Vary'] = 'Accept-Encoding'
    except Exception:
        pass
    return resp


@app.route('/')
def index():
    return send_from_directory(STATIC_DIR, 'index.html')


@app.route('/static/<path:fname>')
def static_files(fname):
    resp = send_from_directory(STATIC_DIR, fname)
    # v6.4: tunnel TTFB is ~1s per request; let the browser cache assets.
    resp.headers['Cache-Control'] = 'public, max-age=604800, immutable'
    return resp


@app.route('/api/sources')
def api_sources():
    return jsonify({
        'groups': [{'id': gid, 'label': glabel} for gid, glabel in GROUPS],
        'sources': [
            {'id': sid, 'label': cfg['label'], 'short': cfg['short'],
             'group': cfg['group'], 'site': cfg['site'], 'default': cfg['default']}
            for sid, cfg in SUPPORTED_SOURCES.items()
        ],
        'unavailable': [
            {'id': sid, 'label': cfg['label'], 'group': cfg['group'],
             'site': cfg['site'], 'reason': cfg['reason']}
            for sid, cfg in UNAVAILABLE_SOURCES.items()
        ],
        # v4.4: only whether a VIP cookie is configured (and its safe
        # fingerprint), never the cookie itself.
        'netease_vip': {'configured': bool(_netease_cookies()),
                        'fingerprint': _netease_cookie_fingerprint()},
        # v5.1: same for the Kugou token.
        'kugou': {'configured': bool(_kugou_cookies()),
                  'fingerprint': _kugou_cookie_fingerprint()},
    })


@app.route('/api/netease/status')
def api_netease_status():
    '''GET /api/netease/status — is your NetEase VIP wired up?

    No auth beyond the app's own login (see before_request). Response
    never contains the cookie, only configured / valid / vip / vip_type /
    nickname / fingerprint. Use it after setting NETEASE_MUSIC_U and
    restarting: configured=true + valid=true + vip=true means the VIP
    path is live. configured=false means the old behaviour (shared
    default cookie + third-party resolvers). valid=false means the
    cookie expired — re-copy MUSIC_U from music.163.com.
    '''
    return jsonify(_netease_account_status())


@app.route('/api/kugou/status')
def api_kugou_status():
    '''GET /api/kugou/status — is your Kugou token wired up?

    No auth beyond the app's own login (see before_request). Response
    never contains the token, only configured / valid / can_play_vip /
    user_id / fingerprint. Use it after setting KUGOU_TOKEN and
    KUGOU_USERID and restarting: configured=true + valid=true means the
    token is accepted. can_play_vip=false on a free account is expected
    (the account is not VIP); the token still unlocks the official API
    for non-VIP songs. valid=false means the token expired — re-login
    (phone + SMS code) for a new one.
    '''
    return jsonify(_kugou_account_status())


@app.route('/api/search')
def api_search():
    keyword = (request.args.get('q') or '').strip()
    # v5.3: wave 1 = primary sources only; the other supported sources
    # are fallback wave 2 (started only if wave 1 returns < 8 results).
    sources = _auto_sources(SEARCH_PRIMARY_SOURCES)
    fallback_sources = []  # v5.5: only NetEase + Kugou + Migu run
    if not keyword:
        return jsonify({'error': '请输入搜索关键词'}), 400

    @stream_with_context
    def generate():
        yield 'retry: 10000\n\n'
        for msg in search_stream(keyword, sources, fallback_sources):
            yield msg

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/playlist/import', methods=['POST'])
def api_playlist_import():
    data = request.get_json(silent=True) or {}
    raw = data.get('text') or ''
    try:
        parsed = parse_playlist_input(raw)
    except ValueError as err:
        return jsonify({'error': str(err)}), 400
    except Exception as err:
        return jsonify({'error': f'解析失败：{err}'}), 400

    entries = [e for e in parsed['entries'] if (e.get('title') or '').strip()]
    if not entries:
        return jsonify({'error': '没有解析出任何曲目，请检查格式（每行一首：歌名 - 歌手）'}), 400

    warnings = []
    limit = data.get('limit') or 0
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 0
    if 0 < limit < len(entries):
        entries = entries[:limit]
        warnings.append(f'按设置只导入前 {limit} 首')
    cap = 300
    if len(entries) > cap:
        entries = entries[:cap]
        warnings.append(f'列表超过 {cap} 首，只导入前 {cap} 首')

    # v4.3: sources are auto-selected server-side; a client-supplied list
    # (old UI / old clients) is ignored.
    sources = _auto_sources(_match_sources())

    # duplicate import: this playlist is already in the account's history
    # with the same tracks — do not create a job or re-run matching; open
    # the stored playlist with its already-matched songs playable from the
    # local library. (Use 历史导入 → 重新匹配 to continue matching the rest.)
    existing = _library.find_playlist(_current_user(), parsed['name'], entries)
    if existing:
        try:
            _library.save_playlist(_current_user(), parsed['name'],
                                   parsed['kind'], len(entries), sources,
                                   [{'index': i, 'title': e['title'],
                                     'artist': e.get('artist', ''),
                                     'duration_ms': int(e.get('duration_ms') or 0)}
                                    for i, e in enumerate(entries)])
        except Exception:
            traceback.print_exc()
        stored = existing['entries'] or []
        tracks = []
        for e in stored:
            t = None
            try:
                row = _library.find_track(e['title'], e.get('artist', ''),
                                          int(e.get('duration_ms') or 0))
                song = _library.rebuild_song(row) if row else None
                if song is not None and getattr(song, 'download_url', None):
                    token = REGISTRY.add(song, row['source'] or sources[0])
                    t = _track_payload(song, token)
            except Exception:
                t = None
            tracks.append(t)
        # the playable count is what the library can actually serve right
        # now (it can exceed the stored count when other runs matched more
        # songs since); show that number, and store it back.
        matched_now = sum(1 for t in tracks if t)
        if matched_now != existing['matched']:
            try:
                _library.update_playlist_matched(existing['id'], matched_now)
            except Exception:
                pass
        return jsonify({
            'duplicate': True,
            'playlist_id': existing['id'],
            'name': existing['name'],
            'kind': existing['kind'],
            'total': len(stored),
            'matched': matched_now,
            'sources': existing['sources'],
            'entries': [{'index': i, 'title': e['title'],
                         'artist': e.get('artist', ''),
                         'duration_ms': int(e.get('duration_ms') or 0)}
                        for i, e in enumerate(stored)],
            'tracks': tracks,
            'warnings': warnings,
        })

    job_id = uuid.uuid4().hex[:12]
    job = {
        'id': job_id,
        'name': parsed['name'],
        'kind': parsed['kind'],
        'entries': [{'index': i, 'title': e['title'], 'artist': e.get('artist', ''),
                     'duration_ms': int(e.get('duration_ms') or 0)}
                    for i, e in enumerate(entries)],
        'sources': sources,
        'cancel': False,
        'created': time.time(),
    }
    with PL_LOCK:
        # keep the registry small: drop jobs older than six hours
        # (a big playlist plus interruptions can span hours; matched songs
        # are safe in the library either way)
        stale = [k for k, v in PLAYLISTS.items() if time.time() - v['created'] > 6 * 3600]
        for k in stale:
            PLAYLISTS.pop(k, None)
        PLAYLISTS[job_id] = job

    # per-account history: this import is filed under the current user
    # (Basic Auth username, or the st_auth cookie user), so each account
    # keeps and re-runs only its own playlists
    playlist_id = None
    try:
        playlist_id = _library.save_playlist(
            _current_user(), job['name'], job['kind'], len(job['entries']),
            sources, job['entries'])
        job['playlist_id'] = playlist_id
    except Exception:
        traceback.print_exc()

    return jsonify({
        'job_id': job_id,
        'playlist_id': playlist_id,
        'name': job['name'],
        'kind': job['kind'],
        'sources': sources,
        'entries': job['entries'],
        'total': len(job['entries']),
        'warnings': warnings,
    })


@app.route('/api/playlist/<job_id>/stream')
def api_playlist_stream(job_id):
    job = PLAYLISTS.get(job_id)
    if not job:
        return 'playlist job expired', 404

    @stream_with_context
    def generate():
        yield 'retry: 10000\n\n'
        for msg in _resolve_stream(job):
            yield msg

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/playlist/<job_id>/cancel', methods=['POST'])
def api_playlist_cancel(job_id):
    job = PLAYLISTS.get(job_id)
    if job:
        job['cancel'] = True
    return jsonify({'ok': True})


# ---------------------------------------------------------------------------
# local offline library: matched / played tracks, persisted in SQLite
# ---------------------------------------------------------------------------
@app.route('/api/library')
def api_library():
    q = (request.args.get('q') or '').strip()
    try:
        limit = max(1, min(500, int(request.args.get('limit') or 200)))
    except ValueError:
        limit = 200
    try:
        offset = max(0, int(request.args.get('offset') or 0))
    except ValueError:
        offset = 0
    data = _library.list_tracks(q or None, limit=limit, offset=offset)
    for t in data['tracks']:
        t.pop('source', None)
        t.pop('source_label', None)
    return jsonify(data)


@app.route('/api/library/<int:track_id>/cover')
def api_library_cover(track_id):
    row = _library.get_track(track_id)
    url = (row or {}).get('cover_url')
    if not url or not str(url).startswith('http'):
        return '', 404
    try:
        up = _upstream_get(url, headers={'User-Agent': BROWSER_UA},
                           timeout=(10, 20))
        return Response(up.content, status=up.status_code,
                        headers={'Content-Type': up.headers.get(
                            'Content-Type', 'image/jpeg'),
                            'Cache-Control': 'public, max-age=86400',
                            'Access-Control-Allow-Origin': '*'})
    except Exception:
        return '', 502


# ---------------------------------------------------------------------------
# v4.3: background resolve jobs. The slow part used to be synchronous:
# playing a preview clip blocked the request while 4 sources were tried
# one by one (~50s), and the InstaBox proxy cut the connection at ~21s.
# Now the play endpoint answers in <3s whenever a stored link is alive
# (preview included) and heals in the background; only when the stored
# link is dead does it try one fast parallel pass (<=8s wall) and, if that
# fails too, answer 202 with a job id — the frontend polls
# GET /api/resolve/<job_id> with short requests, so no single request
# ever lives long enough for the proxy to kill it.
# ---------------------------------------------------------------------------
RESOLVE_JOBS = {}
RESOLVE_LOCK = threading.Lock()


def _new_resolve_job(track_id, row):
    """Start (or reuse) a background job that re-matches one library track
    to a full recording. Returns the job id."""
    with RESOLVE_LOCK:
        for jid, job in RESOLVE_JOBS.items():
            if job.get('track_id') == track_id and job.get('status') == 'resolving':
                return jid
        now = time.time()
        for jid in [j for j, job in RESOLVE_JOBS.items()
                    if now - job.get('created', 0) > 600]:
            RESOLVE_JOBS.pop(jid, None)
        job_id = uuid.uuid4().hex[:12]
        RESOLVE_JOBS[job_id] = {'status': 'resolving', 'track_id': track_id,
                                'created': now}

    def run():
        try:
            fresh = _match_entry(
                {'title': row['title'], 'artist': row['artist'],
                 'duration_ms': row['duration_ms']},
                _auto_sources(_match_sources()),
                playlist=row.get('playlist'), use_library=False,
                global_timeout=30)
            if fresh:
                song, source = fresh
                try:
                    _library.save_track(song, source, playlist=row.get('playlist'))
                except Exception:
                    pass
                token = REGISTRY.add(song, source)
                with RESOLVE_LOCK:
                    RESOLVE_JOBS[job_id].update(
                        {'status': 'done', 'token': token,
                         'track': _track_payload(song, token),
                         'preview_only': bool(_is_preview(song))})
            else:
                with RESOLVE_LOCK:
                    RESOLVE_JOBS[job_id]['status'] = 'miss'
        except Exception:
            with RESOLVE_LOCK:
                RESOLVE_JOBS[job_id]['status'] = 'miss'

    threading.Thread(target=run, daemon=True).start()
    return job_id


def _library_play_song(row):
    """Fast path first. Returns (song, source, job_id):
    - stored link alive: return it at once; a preview clip additionally
      kicks off a background heal job (job_id set, song is the preview);
    - stored link dead: one fast parallel re-match (<=8s wall); if that
      finds nothing, return (None, None, job_id) — the caller answers 202
      and the frontend polls the job instead of hanging on one request."""
    song = _library.rebuild_song(row)
    if song is None:
        return None, None, None
    source = row['source']
    url = getattr(song, 'download_url', None)
    alive = False
    if isinstance(url, str) and url.startswith('http'):
        try:
            probe = _upstream_get(url, headers={'Range': 'bytes=0-0'},
                                  stream=True, timeout=(3, 5))
            alive = probe.status_code in (200, 206)
            probe.close()
        except Exception:
            alive = False
    if alive:
        if _is_preview(song):
            return song, source, _new_resolve_job(row['id'], row)
        return song, source, None
    fresh = _match_entry(
        {'title': row['title'], 'artist': row['artist'],
         'duration_ms': row['duration_ms']},
        _auto_sources(_match_sources()),
        playlist=row.get('playlist'), use_library=False, global_timeout=8.0)
    if fresh:
        song, source = fresh
        try:
            _library.save_track(song, source, playlist=row.get('playlist'))
        except Exception:
            pass
        return song, source, None
    return None, None, _new_resolve_job(row['id'], row)


@app.route('/api/library/<int:track_id>/play', methods=['POST'])
def api_library_play(track_id):
    row = _library.get_track(track_id)
    if not row:
        return jsonify({'error': '本地库中没有这首歌'}), 404
    song, source, job_id = _library_play_song(row)
    if song is None:
        if job_id:
            return jsonify({'job_id': job_id, 'status': 'resolving',
                            'message': '链接已失效，正在后台重新解析…'}), 202
        return jsonify({'error': '无法解析这首歌，请重新匹配'}), 502
    token = REGISTRY.add(song, source)
    try:
        _library.touch_played(track_id)
    except Exception:
        pass
    resp = {'token': token, 'track': _track_payload(song, token)}
    if job_id:
        resp['healing'] = job_id
    return jsonify(resp)


@app.route('/api/resolve/<job_id>')
def api_resolve(job_id):
    '''Poll a background resolve job: 202 while it runs, 200 with a fresh
    token when it found a full recording, 502 when it found nothing.'''
    with RESOLVE_LOCK:
        job = RESOLVE_JOBS.get(job_id)
        job = dict(job) if job else None
    if job is None:
        return jsonify({'error': 'no such job'}), 404
    if job['status'] == 'resolving':
        return jsonify({'status': 'resolving'}), 202
    if job['status'] == 'done':
        return jsonify({'status': 'done', 'token': job['token'],
                        'track': job['track'],
                        'preview_only': job.get('preview_only', False)})
    return jsonify({'status': 'miss', 'error': '没有找到完整版'}), 502


@app.route('/api/library/<int:track_id>', methods=['DELETE'])
def api_library_delete(track_id):
    if _library.delete_track(track_id):
        return jsonify({'ok': True})
    return jsonify({'error': 'not found'}), 404


# ---------------------------------------------------------------------------
# imported playlist history, per account
# ---------------------------------------------------------------------------
def _current_user():
    '''Basic Auth username (or the st_auth cookie user); 'local' when the
    server runs without AUTH_USERS (loopback / single-user use).'''
    return getattr(request, '_auth_user', None) or 'local'


HOT_CHARTS = {'hot': 3778678, 'new': 3779629, 'rising': 19723756}

_DISCOVER_CACHE = {'ts': 0, 'data': None}

@app.route('/api/discover')
def api_discover():
    '''Sync NetEase discover: hot playlists + new songs, cached 30 min.'''
    if _DISCOVER_CACHE['data'] and time.time() - _DISCOVER_CACHE['ts'] < 1800:
        return jsonify(_DISCOVER_CACHE['data'])
    headers = {'User-Agent': BROWSER_UA, 'Referer': 'https://music.163.com/'}
    cookies = _netease_cookies()
    playlists, songs = [], []
    try:
        r = _http_get('https://music.163.com/api/playlist/list?cat=%E5%85%A8%E9%83%A8&order=hot&limit=18&offset=0',
                      headers=headers, cookies=cookies, timeout=15).json()
        for pl in r.get('playlists') or []:
            playlists.append({'id': pl.get('id'), 'name': pl.get('name'),
                              'cover': pl.get('coverImgUrl'), 'count': pl.get('trackCount'),
                              'plays': pl.get('playCount')})
    except Exception:
        pass
    try:
        r = _http_get('https://music.163.com/api/discovery/new/songs?areaId=0&limit=20',
                      headers=headers, cookies=cookies, timeout=15).json()
        for t in r.get('data') or []:
            songs.append({'title': t.get('name'),
                          'artist': '/'.join(a.get('name','') for a in (t.get('artists') or [])),
                          'cover': (t.get('album') or {}).get('picUrl')})
    except Exception:
        pass
    data = {'playlists': playlists, 'songs': songs}
    if playlists or songs:
        _DISCOVER_CACHE.update(ts=time.time(), data=data)
    return jsonify(data)


@app.route('/api/discover/<section>')
def api_discover_section(section):
    headers = {'User-Agent': BROWSER_UA, 'Referer': 'https://music.163.com/'}
    cookies = _netease_cookies()
    urls = {
        'playlist': 'https://music.163.com/api/playlist/list?cat=%E5%85%A8%E9%83%A8&order=hot&limit=30&offset=0',
        'radio': 'https://music.163.com/api/djradio/hot?limit=30&offset=0',
        'artist': 'https://music.163.com/api/artist/top?limit=30&offset=0',
        'album': 'https://music.163.com/api/album/new?area=ALL&limit=30&offset=0',
    }
    if section not in urls:
        return jsonify({'items': []})
    try:
        r = _http_get(urls[section], headers=headers, cookies=cookies, timeout=15).json()
    except Exception:
        return jsonify({'items': []})
    items = []
    if section == 'playlist':
        for pl in r.get('playlists') or []:
            items.append({'id': pl.get('id'), 'name': pl.get('name'), 'cover': pl.get('coverImgUrl'),
                          'meta': f"{pl.get('trackCount') or ''} 首", 'kind': 'playlist'})
    elif section == 'radio':
        for d in r.get('djRadios') or []:
            items.append({'id': d.get('id'), 'name': d.get('name'), 'cover': d.get('picUrl'),
                          'meta': (d.get('dj') or {}).get('nickname', ''), 'kind': 'search'})
    elif section == 'artist':
        for a in r.get('artists') or []:
            items.append({'id': a.get('id'), 'name': a.get('name'), 'cover': a.get('picUrl'),
                          'meta': f"{a.get('albumSize') or ''} 张专辑", 'kind': 'search'})
    elif section == 'album':
        for a in r.get('albums') or []:
            items.append({'id': a.get('id'), 'name': a.get('name'), 'cover': a.get('picUrl'),
                          'meta': (a.get('artist') or {}).get('name', ''), 'kind': 'search'})
    return jsonify({'items': items})


@app.route('/api/toplist')
def api_toplist():
    '''Sync NetEase toplist charts.'''
    headers = {'User-Agent': BROWSER_UA, 'Referer': 'https://music.163.com/'}
    try:
        r = _http_get('https://music.163.com/api/toplist', headers=headers,
                      cookies=_netease_cookies(), timeout=15).json()
        charts = [{'id': c.get('id'), 'name': c.get('name'), 'cover': c.get('coverImgUrl'),
                   'update': c.get('updateFrequency')} for c in (r.get('list') or [])]
        return jsonify({'charts': charts})
    except Exception:
        return jsonify({'charts': []})


@app.route('/api/hot')
def api_hot():
    chart = request.args.get('chart', 'hot')
    pid = HOT_CHARTS.get(chart, HOT_CHARTS['hot'])
    name, entries = _netease_from_id(pid)
    return jsonify({'name': name, 'entries': entries[:50]})


@app.route('/api/playlists')
def api_playlists():
    return jsonify({'playlists': _library.list_playlists(_current_user())})


_PRERESOLVE_LAST = {}
_PRERESOLVE_LOCK = threading.Lock()


def _preresolve_playlist(pid, entries):
    '''v6.9: background-convert old-source playlist entries to current
    sources so tapping a song does not wait on re-resolution.'''
    sources = _auto_sources(_match_sources())
    done = 0
    for e in entries or []:
        try:
            row = _library.find_track(e['title'], e.get('artist', ''),
                                      int(e.get('duration_ms') or 0))
            if row and row.get('source') in sources:
                continue
            hit = _match_entry({'title': e['title'],
                                'artist': e.get('artist', ''),
                                'duration_ms': int(e.get('duration_ms') or 0)},
                               sources, per_source_timeout=8.0,
                               use_library=False, use_cache=False)
            if not hit and e.get('artist'):
                hit = _match_entry({'title': e['title'], 'artist': '',
                                    'duration_ms': 0},
                                   sources, per_source_timeout=8.0,
                                   use_library=False, use_cache=False,
                                   min_score=0.6)
            if hit:
                _library.save_track(hit[0], hit[1])
                done += 1
        except Exception:
            continue
    _timing_log(f'playlist preresolve pid={pid} converted={done}')


@app.route('/api/playlists/<int:pid>')
def api_playlist_get(pid):
    row = _library.get_playlist(_current_user(), pid)
    if not row:
        return jsonify({'error': 'not found'}), 404
    with _PRERESOLVE_LOCK:
        last = _PRERESOLVE_LAST.get(pid, 0)
        if time.time() - last > 3600:
            _PRERESOLVE_LAST[pid] = time.time()
            threading.Thread(target=_preresolve_playlist,
                             args=(pid, row['entries']), daemon=True).start()
    return jsonify(row)


@app.route('/api/playlists/<int:pid>/rematch', methods=['POST'])
def api_playlist_rematch(pid):
    '''Start a new match job from a stored playlist. Library hits are
    replayed first (see _resolve_stream), so the run resumes at the
    saved progress instead of restarting from 0; the history row's
    matched count is refreshed in place.'''
    row = _library.get_playlist(_current_user(), pid)
    if not row:
        return jsonify({'error': 'not found'}), 404
    entries = row['entries'] or []
    sources = _auto_sources(_match_sources())
    job_id = uuid.uuid4().hex[:12]
    job = {
        'id': job_id,
        'name': row['name'],
        'kind': row['kind'],
        'entries': [{'index': i, 'title': e['title'], 'artist': e.get('artist', ''),
                     'duration_ms': int(e.get('duration_ms') or 0)}
                    for i, e in enumerate(entries)],
        'sources': sources,
        'cancel': False,
        'created': time.time(),
        'playlist_id': pid,
    }
    with PL_LOCK:
        stale = [k for k, v in PLAYLISTS.items()
                 if time.time() - v['created'] > 6 * 3600]
        for k in stale:
            PLAYLISTS.pop(k, None)
        PLAYLISTS[job_id] = job
    return jsonify({
        'job_id': job_id,
        'playlist_id': pid,
        'name': job['name'],
        'kind': job['kind'],
        'sources': sources,
        'entries': job['entries'],
        'total': len(job['entries']),
        'warnings': [],
    })


@app.route('/api/playlists/<int:pid>', methods=['DELETE'])
def api_playlist_delete(pid):
    if _library.delete_playlist(_current_user(), pid):
        return jsonify({'ok': True})
    return jsonify({'error': 'not found'}), 404


def _upstream_get(url, headers=None, cookies=None, stream=False, timeout=(10, 30)):
    '''Upstream fetch with a Chrome TLS fingerprint first, plain requests
    as fallback. Upstream audio/CDN hosts drop plain-requests fingerprints
    the same way music.163.com does.'''
    headers = dict(headers or {})
    last_err = None
    if _cc_requests is not None:
        try:
            return _cc_requests.get(url, headers=headers, cookies=cookies,
                                    stream=stream, timeout=timeout,
                                    impersonate=_CC_IMPERSONATE)
        except Exception as err:
            last_err = err
    try:
        return requests.get(url, headers=headers, cookies=cookies,
                            stream=stream, timeout=timeout, verify=False)
    except Exception as err:
        raise last_err if last_err is not None else err


_CACHE_DOWNLOADING = set()
_CACHE_DL_LOCK = threading.Lock()
_CACHE_PRUNE_LAST = [0.0]


def _cache_path(track_id, ext):
    return os.path.join(CACHE_DIR, f'{int(track_id)}.{(ext or "mp3").lstrip(".").lower()}')


def _cache_lookup(track_id):
    '''Fresh cached file path for a track, or None. Verifies the file
    actually exists; a stale row whose file is gone is cleaned up.'''
    try:
        row = _library.cache_get(track_id)
    except Exception:
        return None
    if not row:
        return None
    if time.time() - float(row['cached_at'] or 0) > CACHE_TTL_SECONDS:
        return None
    path = os.path.join(CACHE_DIR, row['filename'])
    if not os.path.exists(path):
        try:
            _library.cache_delete(track_id)
        except Exception:
            pass
        return None
    return path


def _cache_remove(row):
    try:
        _library.cache_delete(row['track_id'])
    except Exception:
        pass
    try:
        p = os.path.join(CACHE_DIR, row['filename'])
        if os.path.exists(p):
            os.remove(p)
    except Exception:
        pass


def _cache_prune():
    '''Drop entries older than 24h, then the least-recently-played ones
    while the cache is over 5 GiB. Throttled to once a minute on the
    stream path; a completed download forces a run.'''
    now = time.time()
    if now - _CACHE_PRUNE_LAST[0] < 60:
        return
    _CACHE_PRUNE_LAST[0] = now
    try:
        for row in _library.cache_expired(now - CACHE_TTL_SECONDS):
            _cache_remove(row)
        while _library.cache_total_bytes() > CACHE_MAX_BYTES:
            oldest = _library.cache_oldest(1)
            if not oldest:
                break
            _cache_remove(oldest[0])
    except Exception:
        traceback.print_exc()


def _cache_download(track_id, url, headers, cookies, ext):
    '''Background: fetch the whole audio file once and store it. The temp
    file is renamed only on success, so a partial download is never
    served; a failed download simply leaves the track uncached and the
    next play retries it.'''
    # lossless files are ~30x bigger and would eat the 5 GiB cache in a few
    # dozen songs — never cache them, just stream them from the upstream
    if (ext or 'mp3').lstrip('.').lower() in LOSSLESS_EXTS:
        return
    with _CACHE_DL_LOCK:
        if track_id in _CACHE_DOWNLOADING:
            return
        _CACHE_DOWNLOADING.add(track_id)
    tmp = os.path.join(CACHE_DIR, f'.{int(track_id)}.tmp')
    try:
        if _cache_lookup(track_id):
            return
        up = _upstream_get(url, headers=headers, cookies=cookies,
                           stream=True, timeout=(10, 60))
        length = int(up.headers.get('Content-Length') or 0)
        if length > 200 * 1024 * 1024:
            up.close()
            return
        size = 0
        try:
            with open(tmp, 'wb') as fh:
                for chunk in up.iter_content(chunk_size=256 * 1024):
                    if chunk:
                        fh.write(chunk)
                        size += len(chunk)
                        if size > 200 * 1024 * 1024:
                            raise ValueError('audio too large to cache')
        finally:
            up.close()
        if size < 1024:
            return
        final = _cache_path(track_id, ext)
        os.replace(tmp, final)
        _library.cache_put(track_id, os.path.basename(final), size, ext)
        _CACHE_PRUNE_LAST[0] = 0.0
        _cache_prune()
    except Exception:
        traceback.print_exc()
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        with _CACHE_DL_LOCK:
            _CACHE_DOWNLOADING.discard(track_id)


@app.route('/api/cache')
def api_cache():
    '''Cache status: size, cap, TTL and the cached songs.'''
    try:
        rows = _library.cache_list()
    except Exception:
        rows = []
    total = sum(int(r.get('bytes') or 0) for r in rows)
    return jsonify({
        'ttl_hours': 24,
        'max_bytes': CACHE_MAX_BYTES,
        'total_bytes': total,
        'count': len(rows),
        'items': rows,
    })


def _refresh_entry(entry):
    '''Re-resolve an entry whose upstream URL went stale, in place.

    Aggregator audio links are often signed or short-lived, so a song
    matched hours ago can be dead when it is finally played. Re-match the
    same title/artist from scratch (library ignored, so the fresh search
    returns a live URL, preferring normal quality), save the fresh song to
    the library and swap it into the entry; the caller's token keeps
    working. Returns True if the entry now carries a fresh URL.'''
    song = entry['song_info']
    title = getattr(song, 'song_name', '') or ''
    artist = getattr(song, 'singers', '') or ''
    if not title:
        return False
    # v4.7: use the same source list as the match race, including NetEase
    # when the VIP cookie is set. The old hardcoded aggregator-only list
    # left out the one source that is fast and reliable from this egress,
    # so a stale link often could not be re-resolved at all (and the
    # player answered 502) even though NetEase had the full track.
    # v4.9: try NetEase alone first — its official EAPI answers in ~2s,
    # while racing every source can take up to 10s and the player sits at
    # 0:00 with no feedback meanwhile. Only if NetEase finds nothing do
    # we fall back to the full race.
    sources = _auto_sources(_match_sources())
    refresh_t0 = time.time()
    entry_data = {'title': title, 'artist': artist, 'duration_ms': 0}
    fresh = None
    if _netease_cookies() and 'NeteaseMusicClient' in sources:
        fresh = _match_entry(entry_data, ['NeteaseMusicClient'],
                             per_source_timeout=5.0, use_library=False,
                             use_cache=False)
    if not fresh:
        fresh = _match_entry(entry_data, sources,
                             per_source_timeout=10.0, use_library=False,
                             use_cache=False)
    if not fresh and artist:
        # v6.9: title+artist can miss (wrong/extra artist in old playlist
        # data); retry title-only with a looser score.
        fresh = _match_entry({'title': title, 'artist': '', 'duration_ms': 0},
                             sources, per_source_timeout=8.0,
                             use_library=False, use_cache=False, min_score=0.6)
    _timing_log(f'stream refresh sec={time.time()-refresh_t0:.2f} ok={bool(fresh)} title={title!r}')
    if not fresh:
        entry['_refresh_failed_at'] = time.time()
        return False
    new_song, source = fresh
    try:
        _library.save_track(new_song, source)
    except Exception:
        pass
    client = MANAGER.client(source)
    headers = dict(getattr(client, 'default_download_headers', {}) or {})
    headers.update(dict(getattr(new_song, 'default_download_headers', {}) or {}))
    cookies = dict(getattr(client, 'default_download_cookies', {}) or {})
    cookies.update(dict(getattr(new_song, 'default_download_cookies', {}) or {}))
    entry['song_info'] = new_song
    entry['source'] = source
    entry['headers'] = headers
    entry['cookies'] = cookies
    return True


@app.route('/api/stream/<token>')
def api_stream(token):
    '''Proxy the upstream audio with Range support so <audio> can seek.

    Played songs are cached on the server for 24h (5 GiB cap, oldest
    evicted first); a replay is served from the cache instead of the
    upstream, so a dead or expired upstream link cannot stop it.'''
    entry = REGISTRY.get(token)
    if not entry:
        return 'expired', 404
    song = entry['song_info']
    url = getattr(song, 'download_url', None)
    if not isinstance(url, str) or not url.startswith('http'):
        return 'no audio url', 404
    ext = (str(song.ext) or 'mp3').lstrip('.').lower()
    # the library id is the cache key: a track that actually plays is
    # saved on its first (no-Range) request, so later Range requests
    # find it too
    track_id = None
    try:
        if not request.headers.get('Range'):
            track_id = _library.save_track(song, entry.get('source'))
        else:
            row = _library.find_track(getattr(song, 'song_name', '') or '',
                                      getattr(song, 'singers', '') or '', 0)
            track_id = row['id'] if row else None
    except Exception:
        track_id = None
    if track_id:
        cached = _cache_lookup(track_id)
        if cached:
            try:
                _library.cache_touch(track_id)
            except Exception:
                pass
            _cache_prune()
            resp = send_file(cached,
                             mimetype=RESULT_EXT_TO_MIME.get(ext, 'application/octet-stream'),
                             conditional=True)
            resp.headers['Cache-Control'] = 'no-cache'
            resp.headers['Access-Control-Allow-Origin'] = '*'
            return resp
        # no cache yet: start a background download on the first request
        # of a play; this playback still proxies the upstream. Preview clips
        # are never cached: a cached 29s clip would keep serving as "the
        # song" and block a later full-version match from being stored.
        if not request.headers.get('Range') and not _is_preview(song):
            threading.Thread(target=_cache_download,
                             args=(track_id, url, dict(entry['headers']),
                                   entry['cookies'], ext), daemon=True).start()

    # v6.3: iOS playback through the Cloudflare/InstaBox tunnel stalls
    # (15s to start, stops after ~17s) even though the server sends the
    # audio in <1s. Redirect iOS straight to the upstream CDN; desktop
    # keeps the proxy (visualizer needs same-origin/CORS).
    ua = request.headers.get('User-Agent') or ''
    is_ios = bool(re.search(r'iPhone|iPad|iPod', ua))
    if True:
        if entry.get('source') not in ('NeteaseMusicClient', 'MiguMusicClient',
                                       'KugouMusicClient'):
            # v6.8: old playlist entries matched to blocked aggregators
            # (JBSou etc.) carry dead links; re-resolve to a live source
            # before playing instead of redirecting to the dead URL.
            if _refresh_entry(entry):
                song = entry['song_info']
                url = getattr(song, 'download_url', None)
                ext = (str(song.ext) or 'mp3').lstrip('.').lower()
        # v7.2: desktop proxying through the tunnel stutters too
        # (10 MB body took ~7s, browser kept re-requesting ranges).
        # Direct for NetEase/Migu everywhere and Kugou on desktop;
        # Kugou on iOS still proxies (direct links error there).
        if entry.get('source') in ('NeteaseMusicClient', 'MiguMusicClient') or \
                (entry.get('source') == 'KugouMusicClient' and not is_ios):
            _timing_log(f'stream redirect-direct song={getattr(song, "song_name", "")!r} source={entry.get("source")} range={request.headers.get("Range") or "-"}')
            return redirect(url, code=302)

    upstream_headers = dict(entry['headers'])
    range_header = request.headers.get('Range')
    if range_header:
        upstream_headers['Range'] = range_header

    stream_t0 = time.time()
    try:
        up = _upstream_get(url, headers=upstream_headers, cookies=entry['cookies'],
                           stream=True, timeout=(10, 30))
        _timing_log(f'stream upstream sec={time.time()-stream_t0:.2f} status={up.status_code} range={range_header or "-"} song={getattr(song, "song_name", "")!r} source={entry.get("source")}')
        if up.status_code >= 400 and up.status_code != 416:
            up.close()
            raise ValueError(f'upstream status {up.status_code}')
    except Exception:
        # the stored link went stale (expired/signed URL) — re-resolve once
        # and retry with the fresh link instead of failing the playback
        if time.time() - entry.get('_refresh_failed_at', 0) < 60:
            return 'upstream error', 502
        if not _refresh_entry(entry):
            return 'upstream error', 502
        url = getattr(entry['song_info'], 'download_url', None)
        if not isinstance(url, str) or not url.startswith('http'):
            return 'no audio url', 502
        ext = (str(entry['song_info'].ext) or 'mp3').lstrip('.').lower()
        upstream_headers = dict(entry['headers'])
        if range_header:
            upstream_headers['Range'] = range_header
        try:
            up = _upstream_get(url, headers=upstream_headers,
                               cookies=entry['cookies'], stream=True,
                               timeout=(10, 30))
            if up.status_code >= 400 and up.status_code != 416:
                up.close()
                return 'upstream error', 502
        except Exception as err:
            return f'upstream error: {err}', 502

    ext = (str(song.ext) or 'mp3').lstrip('.').lower()
    resp_headers = {
        'Content-Type': RESULT_EXT_TO_MIME.get(ext, 'application/octet-stream'),
        'Accept-Ranges': 'bytes',
        'Cache-Control': 'no-cache',
        # <audio crossorigin="anonymous"> needs a CORS header to load at all
        'Access-Control-Allow-Origin': '*',
        'X-Accel-Buffering': 'no',
    }
    for h in ('Content-Length', 'Content-Range'):
        if h in up.headers:
            resp_headers[h] = up.headers[h]

    def generate():
        sent = 0
        first_chunk_sec = None
        try:
            for chunk in up.iter_content(chunk_size=16 * 1024):
                if chunk:
                    if first_chunk_sec is None:
                        first_chunk_sec = time.time() - stream_t0
                    sent += len(chunk)
                    yield chunk
        finally:
            _timing_log(f'stream body sec={time.time()-stream_t0:.2f} first_chunk_sec={first_chunk_sec if first_chunk_sec is None else round(first_chunk_sec, 2)} bytes={sent} range={range_header or "-"}')
            up.close()

    return Response(stream_with_context(generate()), status=up.status_code,
                    headers=resp_headers)


@app.route('/api/stream/<token>/refresh', methods=['POST'])
def api_stream_refresh(token):
    '''Re-resolve a token whose upstream audio URL went stale.

    Aggregator audio links are often signed or short-lived, and the
    upstream can reset mid-stream; the <audio> element then errors –
    including in the background, where the user only sees a dead lock
    screen. Re-match the same title/artist from scratch (library
    ignored, so the fresh search returns a live URL), mint a new token
    and return it; the frontend swaps it in and keeps playing.'''
    entry = REGISTRY.get(token)
    if not entry:
        return jsonify({'error': 'expired'}), 404
    song = entry['song_info']
    title = getattr(song, 'song_name', '') or ''
    artist = getattr(song, 'singers', '') or ''
    if not title:
        return jsonify({'error': '无法重新解析'}), 502
    sources = _match_sources()  # v5.5: NetEase + Kugou + Migu only
    fresh = _match_entry({'title': title, 'artist': artist,
                          'duration_ms': 0},
                         sources, use_library=False, use_cache=False)
    if not fresh:
        return jsonify({'error': '无法重新解析'}), 502
    new_song, source = fresh
    try:
        _library.save_track(new_song, source)
    except Exception:
        pass
    new_token = REGISTRY.add(new_song, source)
    return jsonify({'token': new_token,
                    'track': _track_payload(new_song, new_token)})


_COVER_CACHE = {}
_COVER_CACHE_LOCK = threading.Lock()


@app.route('/api/cover/<token>')
def api_cover(token):
    '''v6.5: redirect straight to the upstream cover (200px thumbnail
    for NetEase) instead of proxying through the tunnel.'''
    entry = REGISTRY.get(token)
    if not entry:
        return '', 404
    url = getattr(entry['song_info'], 'cover_url', None)
    if not isinstance(url, str) or not url.startswith('http'):
        return '', 404
    if 'music.126.net' in url and 'param=' not in url:
        url += ('&' if '?' in url else '?') + 'param=200y200'
    return redirect(url, code=302)
    with _COVER_CACHE_LOCK:
        cached = _COVER_CACHE.get(url)
    if cached:
        content, content_type = cached
        return Response(content, status=200,
                        headers={'Content-Type': content_type,
                                 'Cache-Control': 'public, max-age=86400',
                                 'Access-Control-Allow-Origin': '*'})
    try:
        # v6.0: covers took 1.5-7.3s and competed with audio; short timeout,
        # cache successes, fail fast to the placeholder.
        up = _upstream_get(url, headers={'User-Agent': entry['headers'].get('User-Agent', 'Mozilla/5.0')},
                           timeout=(3, 6))
        content_type = up.headers.get('Content-Type', 'image/jpeg')
        if up.status_code == 200 and up.content:
            with _COVER_CACHE_LOCK:
                if len(_COVER_CACHE) > 500:
                    _COVER_CACHE.clear()
                _COVER_CACHE[url] = (up.content, content_type)
        return Response(up.content, status=up.status_code,
                        headers={'Content-Type': content_type,
                                 'Cache-Control': 'public, max-age=86400',
                                 'Access-Control-Allow-Origin': '*'})
    except Exception:
        return '', 502


@app.route('/api/lyric/<token>')
def api_lyric(token):
    entry = REGISTRY.get(token)
    if not entry:
        return jsonify({'lyric': ''})
    lyric = getattr(entry['song_info'], 'lyric', '') or ''
    if not lyric and entry.get('source') == 'NeteaseMusicClient':
        # v6.5: fast search parse skips lyrics; fetch on first play.
        try:
            song_id = getattr(entry['song_info'], 'identifier', None)
            if song_id:
                resp = requests.post(
                    'https://interface3.music.163.com/api/song/lyric',
                    data={'id': song_id, 'cp': 'false', 'tv': '0', 'lv': '0',
                          'rv': '0', 'kv': '0', 'yv': '0', 'ytv': '0', 'yrv': '0'},
                    headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://music.163.com/'},
                    timeout=(3, 6))
                lyric = ((resp.json() or {}).get('lrc') or {}).get('lyric') or ''
                entry['song_info'].lyric = lyric
        except Exception:
            lyric = ''
    return jsonify({'lyric': lyric})


@app.route('/api/download', methods=['POST'])
def api_download():
    data = request.get_json(force=True, silent=True) or {}
    token = data.get('token')
    entry = REGISTRY.get(token)
    if not entry:
        return jsonify({'error': '曲目已过期，请重新搜索'}), 404
    download_id = uuid.uuid4().hex[:16]
    _set_dl(download_id, status='starting', downloaded=0, total=0,
            name=str(entry['song_info'].song_name))
    threading.Thread(target=run_download, args=(download_id, token), daemon=True).start()
    return jsonify({'download_id': download_id})


@app.route('/api/download/<download_id>/progress')
def api_download_progress(download_id):
    @stream_with_context
    def generate():
        yield 'retry: 10000\n\n'
        while True:
            rec = _get_dl(download_id)
            if not rec:
                yield 'event: error\ndata: {"message":"unknown download"}\n\n'
                return
            yield f'event: progress\ndata: {json.dumps(rec, ensure_ascii=False)}\n\n'
            if rec.get('status') in ('done', 'error'):
                return
            time.sleep(0.3)

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/file/<download_id>')
def api_file(download_id):
    rec = _get_dl(download_id)
    if not rec or rec.get('status') != 'done' or not rec.get('path'):
        return 'not ready', 404
    path = rec['path']
    return send_from_directory(os.path.dirname(path), os.path.basename(path), as_attachment=True)


@app.route('/api/downloads')
def api_downloads():
    """List audio files already downloaded to disk (survives restart/reload).

    v4.2: the download drawer used to be fed only from in-memory state, so
    it was blank after a refresh even when files were on disk. The drawer
    now loads this list when it opens.
    """
    items = []
    try:
        for source in sorted(os.listdir(DOWNLOAD_DIR)):
            sub = os.path.join(DOWNLOAD_DIR, source)
            if not os.path.isdir(sub):
                continue
            for name in os.listdir(sub):
                if name.endswith('.part'):
                    continue
                path = os.path.join(sub, name)
                if not os.path.isfile(path):
                    continue
                items.append({'source': source, 'name': name,
                              'size': os.path.getsize(path),
                              'mtime': int(os.path.getmtime(path))})
    except FileNotFoundError:
        pass
    items.sort(key=lambda x: -x['mtime'])
    return jsonify({'downloads': items[:100]})


@app.route('/api/downloads/file/<source>/<path:name>')
def api_downloads_file(source, name):
    """Serve a previously downloaded file. v4.2."""
    base = os.path.realpath(os.path.join(DOWNLOAD_DIR, source))
    root = os.path.realpath(DOWNLOAD_DIR)
    if os.path.commonpath([base, root]) != root:
        return 'not found', 404
    return send_from_directory(base, name, as_attachment=True)


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    # Docker containers must listen on 0.0.0.0; local users can set HOST=127.0.0.1.
    host = os.environ.get('HOST', '0.0.0.0')
    print(f'\n  🎵  Music player running at  http://{host}:{port}\n')
    app.run(host=host, port=port, threaded=True, debug=False)
