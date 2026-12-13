'use strict';

/* ------------------------------------------------------------------ */
/* auth: v4.1 form login — session expired (401) goes back to /login
   instead of failing silently; the 退出 button clears the session.  */
/* ------------------------------------------------------------------ */
(function () {
  const _fetch = window.fetch.bind(window);
  let _redirecting = false;
  window.fetch = function (url, opts) {
    return _fetch(url, opts).then((res) => {
      if (res.status === 401 && !_redirecting) {
        _redirecting = true;
        location.href = '/login?next=' + encodeURIComponent(location.pathname + location.search);
      }
      return res;
    });
  };
})();

/* ------------------------------------------------------------------ */
/* state + refs                                                        */
/* ------------------------------------------------------------------ */
const $ = (s) => document.querySelector(s);
const audio = $('#audio');
const tracks = new Map();          // token -> payload
let queue = [];                    // ordered tokens (play order)
let currentToken = null;
let searchES = null;
let sources = [];

/* ------------------------------------------------------------------ */
/* v4.3: no source picker any more. Sources are auto-selected on the
   server (live latency + success rate + region) and are never shown:
   no chips, no popover, no source names in rows. Search just sends the
   keyword; the server races the sources and returns the fastest
   confident match.                                                  */
/* ------------------------------------------------------------------ */
/* SSE over fetch: EventSource does not reliably carry Basic Auth (or
   any credentials) on iOS Safari, so streams silently 401 and the UI
   sits at "匹配中 0 / N" forever. fetch with credentials:'include'
   sends the session cookie (and the cached Basic Auth) on every
   request, including Safari. Same event names as EventSource.        */
/* ------------------------------------------------------------------ */
function openSSE(url, handlers) {
  const ctrl = new AbortController();
  const stream = {
    closed: false,
    close() { this.closed = true; ctrl.abort(); },
  };
  (async () => {
    let buf = '';
    try {
      const res = await fetch(url, { credentials: 'include', signal: ctrl.signal });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const reader = res.body.getReader();
      const dec = new TextDecoder();
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let idx;
        while ((idx = buf.indexOf('\n\n')) >= 0) {
          const raw = buf.slice(0, idx);
          buf = buf.slice(idx + 2);
          // v4.8: cancelled mid-flight (user started a new search) — drop
          // buffered events instead of dispatching them into the new
          // search: an old stream's late `done` used to null out the new
          // search's handle and leave its results un-cancellable.
          if (stream.closed) return;
          let ev = 'message', data = '';
          for (const line of raw.split('\n')) {
            if (line.startsWith('event:')) ev = line.slice(6).trim();
            else if (line.startsWith('data:')) data += line.slice(5).replace(/^ /, '') + '\n';
          }
          if (ev === 'message' || !data) continue;
          const fn = handlers[ev];
          if (fn) { try { fn(JSON.parse(data)); } catch { /* ignore bad frame */ } }
        }
      }
    } catch (err) {
      if (!stream.closed && handlers.onerror) handlers.onerror(err);
      return;
    }
    if (!stream.closed && handlers.eof) handlers.eof();
  })();
  return stream;
}

/* ------------------------------------------------------------------ */
/* search (real-time SSE stream)                                       */
/* ------------------------------------------------------------------ */
$('#searchForm').addEventListener('submit', (e) => { e.preventDefault(); runSearch(); });

function runSearch() {
  const q = $('#searchInput').value.trim();
  if (!q) return;
  if (searchES) { searchES.close(); searchES = null; }
  hideLibrary();
  exitPlaylist();

  tracks.clear(); queue = [];
  $('#results').innerHTML = '';
  $('#placeholder').hidden = true;
  $('#resultsHead').hidden = false;
  $('#searchHead').hidden = true;
  // v4.8: the button stays enabled while searching — a new keyword starts
  // a new search at once (the old stream is closed above). Disabling it
  // was why "换关键词无法搜索" while the first search was still running.

  const pending = new Set();
  let count = 0;
  let finished = false;
  setStatus(true, '搜索中…');

  const url = `/api/search?q=${encodeURIComponent(q)}`;
  const es = openSSE(url, {
    result(ev) {
      const t = ev;
      tracks.set(t.token, t);
      queue.push(t.token);
      addRow(t);
      count++;
      $('#searchCount').textContent = `搜索“${q}”，找到 ${count} 首单曲`;
      applySearchPage();
    },
    source_start() {},
    source_done(ev) { pending.delete(ev.source); },
    source_error(ev) { pending.delete(ev.source); },
    done() {
      finished = true;
      es.close(); searchES = null;
      if (count === 0) {
        $('#resultsHead').hidden = true;
        $('#placeholder').hidden = false;
        $('#placeholder').querySelector('h2').textContent = '没有找到结果';
        $('#placeholder').querySelector('p').textContent = '换个关键词，或在上方启用更多音乐源。';
        setStatus(false, '');
      } else {
        setStatus(false, ''); applySearchPage();
      }
    },
    onerror() {
      if (finished) return;
      es.close(); searchES = null;
      setStatus(false, count ? `共 ${count} 首` : '');
      if (count === 0) toast('搜索连接中断，请重试');
    },
  });
  searchES = es;
}

function setStatus(busy, text) {
  const el = $('#searchStatus');
  el.innerHTML = (busy ? '<span class="spin"></span>' : '') + (text || '');
}

/* ------------------------------------------------------------------ */
/* result rows                                                         */
/* ------------------------------------------------------------------ */
function rowInner(t) {
  // v7.0: row covers load straight from the upstream CDN (100px thumb),
  // never through the tunnel, so they cannot starve the audio stream.
  const thumb = t.cover_url
    ? t.cover_url + (t.cover_url.includes('music.126.net') && !t.cover_url.includes('param=')
        ? (t.cover_url.includes('?') ? '&' : '?') + 'param=100y100' : '')
    : '';
  const cover = thumb
    ? `<img src="${esc(thumb)}" loading="lazy" referrerpolicy="no-referrer" onerror="this.style.display='none';this.nextElementSibling.style.display='grid'"><span class="ph" style="display:none">♪</span>`
    : `<span class="ph">♪</span>`;
  return `
    <div class="r-cover">
      ${cover}
      <span class="eq"><i></i><i></i><i></i></span>
    </div>
    <div class="r-title">
      <div class="name">${esc(t.song_name)}</div>
      <div class="artist">${esc(t.singers)}${t.album ? ' - ' + esc(t.album) : ''}</div>
    </div>
    <div class="r-album">${esc(t.album) || '—'}</div>
    <div class="r-dur">${esc(t.duration) || '—'}</div>
    <div class="r-size ${t.lossless ? 'lossless' : ''}">${esc(t.file_size) || '—'}</div>
    <div class="r-src">${t.source_label ? `<span class="tag src">${esc(t.source_label)}${t.latency_ms ? ' · ' + (t.latency_ms >= 1000 ? (t.latency_ms/1000).toFixed(1) + 's' : t.latency_ms + 'ms') : ''}</span>` : ''}${t.approx ? '<span class="tag approx" title="只找到不同版本（Remix / Live 等）">近似</span>' : ''}${t.preview_only ? '<span class="tag preview" title="这个音源只有约30秒试听，不是完整版">仅试听</span>' : ''}</div>
    <div class="r-act">
      <button class="a-play" title="播放">${ICON_PLAY}</button>
      <button class="a-dl" title="下载">${ICON_DL}</button>
    </div>`;
}

function wireRow(li, t) {
  li.querySelector('.a-play').onclick = (e) => { e.stopPropagation(); play(t.token); };
  li.querySelector('.a-dl').onclick = (e) => { e.stopPropagation(); startDownload(t.token, e.currentTarget); };
  li.ondblclick = () => play(t.token);
  // phones have no double-click: a single tap on the row plays it
  li.onclick = () => play(t.token);
}

function addRow(t) {
  const li = document.createElement('li');
  li.className = 'row';
  li.dataset.token = t.token;
  li.innerHTML = rowInner(t);
  wireRow(li, t);
  $('#results').appendChild(li);
  return li;
}

/* turn a playlist placeholder row into a real, playable row */
function fillRow(li, t) {
  li.classList.remove('pending', 'miss');
  li.dataset.token = t.token;
  li.innerHTML = rowInner(t);
  wireRow(li, t);
}

const ICON_PAUSE = `<svg viewBox="0 0 24 24" width="16" height="16"><path d="M6 5h4v14H6zM14 5h4v14h-4z" fill="currentColor"/></svg>`;
const ICON_PLAY = `<svg viewBox="0 0 24 24" width="16" height="16"><path d="M8 5v14l11-7z" fill="currentColor"/></svg>`;
const ICON_DL = `<svg viewBox="0 0 24 24" width="16" height="16"><path d="M12 3v10m0 0l-4-4m4 4l4-4M5 19h14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const esc = (s) => (s || '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

/* ------------------------------------------------------------------ */
/* playback + Web Audio visualizer                                     */
/* ------------------------------------------------------------------ */
let audioCtx = null, analyser = null, srcNode = null, vizData = null, vizRAF = null;

// the spectrum canvas is hidden below 1200px anyway; on iOS the graph also
// breaks background playback, so only build it on a wide desktop browser
const HAS_VIZ = false; // v7.2: direct CDN playback has no CORS; the
// Web Audio graph would mute it, so the visualizer stays off.

function ensureAudioGraph() {
  if (!HAS_VIZ || audioCtx) return;
  const AC = window.AudioContext || window.webkitAudioContext;
  audioCtx = new AC();
  srcNode = audioCtx.createMediaElementSource(audio);
  analyser = audioCtx.createAnalyser();
  analyser.fftSize = 128;
  analyser.smoothingTimeConstant = 0.8;
  srcNode.connect(analyser);
  analyser.connect(audioCtx.destination);
  vizData = new Uint8Array(analyser.frequencyBinCount);
  drawViz();
}

function play(token) {
  const t = tracks.get(token);
  if (!t) return;
  currentToken = token;
  ensureAudioGraph();
  if (audioCtx && audioCtx.state === 'suspended') audioCtx.resume();
  setMediaSession(t);

  audio.src = `/api/stream/${token}`;
  audio.play().catch(() => toast('无法播放该曲目'));

  // now-playing meta
  $('#player').dataset.empty = 'false';
  $('#npTitle').textContent = t.song_name;
  $('#npArtist').textContent = t.singers;
  updateLyricsNow(t);
  const cv = $('#npCover');
  cv.innerHTML = `<div class="np-cover-fallback">♪</div>`;
  // v6.2: cover + lyrics only after audio is actually playing, so they
  // never compete with the stream for the tunnel's connections.
  const deferMeta = () => {
    if (currentToken !== token) return;
    if (t.cover_url) {
      const img = new Image();
      img.onload = () => { cv.innerHTML = ''; cv.appendChild(img); };
      img.src = `/api/cover/${token}`;
    }
    loadLyrics(token);
  };
  if (!audio.paused && audio.readyState >= 3) deferMeta();
  else audio.addEventListener('playing', deferMeta, { once: true });

  document.querySelectorAll('.row.playing').forEach(r => r.classList.remove('playing'));
  const row = document.querySelector(`.row[data-token="${token}"]`);
  if (row) row.classList.add('playing');
}

function step(dir) {
  if (!currentToken) return;
  const i = queue.indexOf(currentToken);
  const next = queue[i + dir];
  if (next) play(next);
}

$('#playBtn').onclick = () => {
  if (!currentToken) { if (queue.length) play(queue[0]); return; }
  if (audio.paused) { if (audioCtx?.state === 'suspended') audioCtx.resume(); audio.play(); }
  else audio.pause();
};

/* lock screen / Control Center: show the track and let its buttons work.
   Without this, iOS shows only the page title and no working controls. */
function setMediaSession(t) {
  if (!('mediaSession' in navigator)) return;
  try {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: t.song_name || '未知曲目',
      artist: t.singers || '',
      album: t.album || '',
      artwork: t.cover_url ? [{ src: location.origin + '/api/cover/' + t.token, sizes: '512x512', type: 'image/jpeg' }] : [],
    });
  } catch { /* older browsers: metadata is best-effort */ }
}
if ('mediaSession' in navigator) {
  try {
    navigator.mediaSession.setActionHandler('play', () => audio.play());
    navigator.mediaSession.setActionHandler('pause', () => audio.pause());
    navigator.mediaSession.setActionHandler('previoustrack', () => step(-1));
    navigator.mediaSession.setActionHandler('nexttrack', () => step(1));
  } catch { /* not supported: ignore */ }
}
$('#prevBtn').onclick = () => step(-1);
$('#nextBtn').onclick = () => step(1);
audio.addEventListener('ended', () => { syncPlayIcon(false); }); // v8.0: never auto-switch
audio.addEventListener('play', () => { syncPlayIcon(true); document.body.classList.add('is-playing'); });
audio.addEventListener('pause', () => { syncPlayIcon(false); document.body.classList.remove('is-playing'); });
// a token's upstream link can die mid-play (signed/short-lived URLs,
// upstream resets) – the element errors and the lock screen goes stale.
// Retry once with a freshly re-resolved token; if that fails too, move
// on to the next song instead of stalling on a dead link.
const refreshed = new Set();
audio.addEventListener('error', async () => {
  const code = audio.error ? audio.error.code : 0;
  const tok = currentToken;
  if (tok && !refreshed.has(tok) && code >= 2 && code <= 4) {
    refreshed.add(tok);
    toast('音频链接失效，正在换个音源…');
    try {
      const data = await fetch(`/api/stream/${tok}/refresh`, { method: 'POST' }).then((r) => r.json());
      if (data && data.token && data.track) {
        const nt = data.token, t = data.track;
        tracks.set(nt, t);
        tracks.delete(tok);
        const qi = queue.indexOf(tok);
        if (qi >= 0) queue[qi] = nt;
        if (pl) { const oi = pl.order.indexOf(tok); if (oi >= 0) pl.order[oi] = nt; }
        currentToken = nt;
        const row = document.querySelector(`.row[data-token="${tok}"]`);
        if (row) row.dataset.token = nt;
        setMediaSession(t);
        audio.src = `/api/stream/${nt}`;
        audio.play().catch(() => toast('无法播放该曲目'));
        return;
      }
    } catch { /* fall through to the failure path */ }
  }
  toast(code === 4 ? '音频加载失败：上游链接失效或被拦截，换个音源再试'
                   : '音频加载失败，请重试');
  syncPlayIcon(false); // v8.0: stay on this song, user decides
});

function syncPlayIcon(playing) {
  document.querySelectorAll('.row .a-play').forEach(b => { b.innerHTML = ICON_PLAY; b.title = '播放'; });
  const cur = document.querySelector('.row.playing .a-play');
  if (cur && playing) { cur.innerHTML = ICON_PAUSE; cur.title = '暂停'; }
  const ip = $('.ic-play'), iq = $('.ic-pause');
  ip.removeAttribute('hidden'); iq.removeAttribute('hidden');
  ip.style.display = playing ? 'none' : 'block';
  iq.style.display = playing ? 'block' : 'none';
  const lp = document.querySelector('.lyr-ic-play'), lq = document.querySelector('.lyr-ic-pause');
  if (lp) { lp.removeAttribute('hidden'); lp.style.display = playing ? 'none' : 'block'; }
  if (lq) { lq.removeAttribute('hidden'); lq.style.display = playing ? 'block' : 'none'; }
}

/* time + seek */
audio.addEventListener('loadedmetadata', () => { $('#durTime').textContent = fmt(audio.duration); $('#lyrDur').textContent = fmt(audio.duration); });
// v4.9: while the player waits for data (e.g. a stale link is being
// re-resolved, ~2s) the time sat at 0:00 with no feedback and looked
// broken — say so instead, and restore the duration once it plays.
/* v7.9: no loading text; buffered range shown as gray fill instead */
audio.addEventListener('playing', () => { if (isFinite(audio.duration)) $('#durTime').textContent = fmt(audio.duration); });
audio.addEventListener('timeupdate', () => {
  const d = audio.duration || 0, c = audio.currentTime || 0;
  $('#curTime').textContent = fmt(c);
  $('#lyrCur').textContent = fmt(c);
  const p = d ? (c / d) * 100 : 0;
  $('#seekFill').style.width = p + '%';
  $('#seekKnob').style.left = p + '%';
  $('#lyrSeekFill').style.width = p + '%';
  $('#lyrSeekKnob').style.left = p + '%';
  syncLyric(c);
});
function fmt(s) { if (!isFinite(s)) return '0:00'; s = Math.floor(s); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; }

dragControl($('#seekTrack'), (ratio) => { if (audio.duration) audio.currentTime = ratio * audio.duration; });
const volFill = $('#volFill');
audio.volume = 0.75;
dragControl($('#volTrack'), (ratio) => { audio.volume = ratio; volFill.style.width = (ratio * 100) + '%'; });

function dragControl(track, onSet) {
  const handle = (e) => {
    const rect = track.getBoundingClientRect();
    const x = (e.touches ? e.touches[0].clientX : e.clientX) - rect.left;
    onSet(Math.min(1, Math.max(0, x / rect.width)));
  };
  let dragging = false;
  const down = (e) => { dragging = true; handle(e); e.preventDefault(); };
  track.addEventListener('mousedown', down);
  track.addEventListener('touchstart', down, { passive: false });
  window.addEventListener('mousemove', (e) => dragging && handle(e));
  window.addEventListener('touchmove', (e) => dragging && handle(e), { passive: false });
  window.addEventListener('mouseup', () => dragging = false);
  window.addEventListener('touchend', () => dragging = false);
}

/* visualizer */
function drawViz() {
  const canvas = $('#viz'), ctx = canvas.getContext('2d');
  const dpr = window.devicePixelRatio || 1;
  const W = canvas.width = 220 * dpr, H = canvas.height = 44 * dpr;
  const render = () => {
    vizRAF = requestAnimationFrame(render);
    ctx.clearRect(0, 0, W, H);
    const bars = 40;
    let data;
    if (analyser && !audio.paused) { analyser.getByteFrequencyData(vizData); data = vizData; }
    const grad = ctx.createLinearGradient(0, 0, W, 0);
    grad.addColorStop(0, '#FFB46B'); grad.addColorStop(1, '#FF6B9D');
    ctx.fillStyle = grad;
    const gap = 2 * dpr, bw = (W - gap * (bars - 1)) / bars;
    for (let i = 0; i < bars; i++) {
      let v;
      if (data) { v = (data[Math.floor(i * data.length / bars)] / 255); }
      else { v = 0.06 + 0.04 * Math.abs(Math.sin(Date.now() / 600 + i)); }
      const bh = Math.max(2 * dpr, v * H);
      const x = i * (bw + gap), y = (H - bh) / 2;
      const r = Math.min(bw / 2, 2 * dpr);
      roundRect(ctx, x, y, bw, bh, r); ctx.fill();
    }
  };
  render();
}
function roundRect(ctx, x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}

/* ------------------------------------------------------------------ */
/* lyrics (synced LRC)                                                 */
/* ------------------------------------------------------------------ */
let lyricLines = [];   // {t, text}
let lyricActive = -1;
let lyricSongName = '';

async function loadLyrics(token) {
  lyricLines = []; lyricActive = -1;
  const scroll = $('#lyricsScroll');
  scroll.innerHTML = '<div class="empty">加载歌词…</div>';
  try {
    const { lyric } = await fetch(`/api/lyric/${token}`).then(r => r.json());
    lyricLines = parseLRC(lyric);
    if (!lyricLines.length) { scroll.innerHTML = '<div class="empty">暂无歌词</div>'; return; }
    scroll.innerHTML = '';
    lyricLines.forEach((l, i) => {
      const d = document.createElement('div');
      d.className = 'lr'; d.dataset.i = i; d.textContent = l.text;
      d.onclick = () => { if (audio.duration) audio.currentTime = l.t; };
      scroll.appendChild(d);
    });
  } catch { scroll.innerHTML = '<div class="empty">暂无歌词</div>'; }
}
function parseLRC(text) {
  if (!text) return [];
  const out = [];
  for (const line of text.split('\n')) {
    const times = [...line.matchAll(/\[(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\]/g)];
    const content = line.replace(/\[[^\]]*\]/g, '').trim();
    if (!content) continue;
    for (const m of times) {
      const t = (+m[1]) * 60 + (+m[2]) + (m[3] ? (+('0.' + m[3])) : 0);
      out.push({ t, text: content });
    }
  }
  return out.sort((a, b) => a.t - b.t);
}
function updateLyricsNow(t) {
  lyricSongName = t.song_name;
  $('#lyricsTitle').textContent = t.song_name;
  $('#lyricsArtist').textContent = t.singers;
  const cv = $('#lyricsCover');
  cv.innerHTML = '<div class="np-cover-fallback">♪</div>';
  if (t.cover_url) {
    const img = new Image();
    img.onload = () => { cv.innerHTML = ''; cv.appendChild(img); };
    img.src = `/api/cover/${currentToken}`;
  }
}
function syncLyric(c) {
  if (!lyricLines.length) return;
  let idx = -1;
  for (let i = 0; i < lyricLines.length; i++) { if (lyricLines[i].t <= c + 0.2) idx = i; else break; }
  if (idx === lyricActive) return;
  lyricActive = idx;
  const scroll = $('#lyricsScroll');
  scroll.querySelectorAll('.lr.active').forEach(e => e.classList.remove('active'));
  const el = scroll.querySelector(`.lr[data-i="${idx}"]`);
  if (el) {
    el.classList.add('active');
    if ($('#lyricsPanel').classList.contains('open')) {
      const top = el.offsetTop - scroll.clientHeight / 2 + el.clientHeight / 2;
      scroll.scrollTo({ top, behavior: 'smooth' });
    }
  }
  // lock screen lyrics: iOS exposes no lyrics channel to web pages, so the
  // current line is published as the Media Session title instead (the song
  // title returns for the intro/outro, where no line applies). The lock
  // screen then shows the lyric line where the song title normally sits,
  // changing line by line as the song plays.
  if ('mediaSession' in navigator && navigator.mediaSession.metadata) {
    try {
      const line = idx >= 0 && lyricLines[idx] ? lyricLines[idx].text : '';
      navigator.mediaSession.metadata.title = line || lyricSongName || '未知曲目';
    } catch { /* best effort: the OS may ignore live title updates */ }
  }
}
function openLyrics() {
  if (!currentToken) return;
  const p = $('#lyricsPanel');
  p.classList.add('open');
  $('#lyricsToggle').classList.add('on');
  $('#dlDrawer').classList.remove('open');
  // jump to the current line right away
  lyricActive = -1;
  syncLyric(audio.currentTime || 0);
}
function closeLyrics() {
  $('#lyricsPanel').classList.remove('open');
  $('#lyricsToggle').classList.remove('on');
}
$('#lyricsToggle').onclick = () => {
  if ($('#lyricsPanel').classList.contains('open')) closeLyrics();
  else openLyrics();
};
// tap the now-playing song (cover / title) to open the lyrics view
document.querySelector('.np-meta').addEventListener('click', (e) => {
  if (e.target.closest('#lyricsToggle')) return; // the 词 button toggles by itself
  openLyrics();
});
$('#lyricsClose').onclick = () => closeLyrics();

/* lyrics-view transport: same audio element, same queue */
$('#lyrPrev').onclick = () => step(-1);
$('#lyrNext').onclick = () => step(1);
$('#lyrPlay').onclick = () => $('#playBtn').click();
dragControl($('#lyrSeekTrack'), (ratio) => { if (audio.duration) audio.currentTime = ratio * audio.duration; });

/* swipe: left on the main view opens lyrics, right on lyrics returns */
function addSwipe(el, { onLeft, onRight }) {
  if (!el) return;
  let x0 = 0, y0 = 0, tracking = false;
  el.addEventListener('touchstart', (e) => {
    if (e.touches.length !== 1) { tracking = false; return; }
    // buttons, inputs, seek/volume drags and the source chips keep their
    // own gestures; everything else on the surface may start a swipe
    if (e.target.closest('input,textarea,select,button,a,.seek-track,.vol-track,.chips')) { tracking = false; return; }
    x0 = e.touches[0].clientX; y0 = e.touches[0].clientY; tracking = true;
  }, { passive: true });
  el.addEventListener('touchend', (e) => {
    if (!tracking) return;
    tracking = false;
    const t = e.changedTouches[0];
    const dx = t.clientX - x0, dy = t.clientY - y0;
    if (Math.abs(dx) < 60 || Math.abs(dx) < Math.abs(dy) * 1.3) return;
    if (dx < 0 && onLeft) onLeft();
    if (dx > 0 && onRight) onRight();
  }, { passive: true });
}
addSwipe(document.querySelector('.results-wrap'), { onLeft: openLyrics });
addSwipe(document.querySelector('.player'), { onLeft: openLyrics });
addSwipe(document.querySelector('#lyricsPanel'), { onRight: closeLyrics });

/* ------------------------------------------------------------------ */
/* downloads                                                           */
/* ------------------------------------------------------------------ */
let dlCount = 0;
const fab = document.createElement('button');
fab.className = 'dl-fab'; fab.title = '下载列表';
fab.innerHTML = `${ICON_DL}<span class="badge">0</span>`;
fab.onclick = () => { loadDlHistory(); $('#dlDrawer').classList.toggle('open'); $('#lyricsPanel').classList.remove('open'); };
document.body.appendChild(fab);
$('#dlClose').onclick = () => $('#dlDrawer').classList.remove('open');

async function startDownload(token, btn) {
  const t = tracks.get(token);
  if (!t) return;
  if (btn) btn.classList.add('busy');
  try {
    const res = await fetch('/api/download', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token })
    }).then(r => r.json());
    if (res.error) { toast(res.error); if (btn) btn.classList.remove('busy'); return; }
    const item = addDlItem(t);
    trackDownload(res.download_id, item, btn);
  } catch {
    toast('下载启动失败'); if (btn) btn.classList.remove('busy');
  }
}

function addDlItem(t) {
  const list = $('#dlList');
  const empty = list.querySelector('.dl-empty'); if (empty) empty.remove();
  const li = document.createElement('li');
  li.className = 'dl-item';
  li.innerHTML = `
    <div class="dl-name">${esc(t.song_name)} · ${esc(t.singers)}</div>
    <div class="dl-bar"><i></i></div>
    <div class="dl-stat"><span class="prog">准备中…</span><span class="s"></span></div>`;
  list.prepend(li);
  dlCount++; fab.classList.add('has'); fab.querySelector('.badge').textContent = dlCount;
  return li;
}

let dlHistoryLoaded = false;
const _dlShown = new Set();
function ensureDlEmpty() {
  const list = $('#dlList');
  if (!list.querySelector('.dl-item') && !list.querySelector('.dl-empty')) {
    const li = document.createElement('li');
    li.className = 'dl-empty';
    li.textContent = '还没有下载，点击歌曲右侧的下载图标开始下载';
    list.appendChild(li);
  }
}
async function loadDlHistory() {
  // v4.2: the drawer used to be fed only from in-memory state, so it was
  // blank after a refresh. Load files already on disk; if there are none,
  // keep the empty state instead of a blank panel.
  if (dlHistoryLoaded) { ensureDlEmpty(); return; }
  dlHistoryLoaded = true;
  try {
    const res = await fetch('/api/downloads').then(r => r.json());
    (res.downloads || []).forEach(d => {
      const key = d.source + '/' + d.name;
      if (_dlShown.has(key)) return;
      _dlShown.add(key);
      const list = $('#dlList');
      const empty = list.querySelector('.dl-empty'); if (empty) empty.remove();
      const li = document.createElement('li');
      li.className = 'dl-item done';
      li.innerHTML = `
        <div class="dl-name">${esc(d.name)}</div>
        <div class="dl-bar"><i style="width:100%"></i></div>
        <div class="dl-stat"><span class="prog">${mb(d.size)}</span><span class="s">完成</span></div>`;
      const a = document.createElement('a');
      a.className = 'dl-save';
      a.href = `/api/downloads/file/${encodeURIComponent(d.source)}/${encodeURIComponent(d.name)}`;
      a.textContent = '↓ 保存到本地';
      a.setAttribute('download', '');
      li.appendChild(a);
      list.appendChild(li);
    });
  } catch { /* history is best-effort; the empty state stays */ }
  ensureDlEmpty();
}

function trackDownload(id, item, btn) {
  const es = openSSE(`/api/download/${id}/progress`, {
    progress(d) {
      const bar = item.querySelector('.dl-bar i');
      const prog = item.querySelector('.prog');
      const s = item.querySelector('.s');
      if (d.status === 'error') {
        item.classList.add('error'); prog.textContent = '失败';
        s.textContent = (d.message || '').slice(0, 24);
        es.close(); if (btn) btn.classList.remove('busy'); return;
      }
      const total = d.total || 0, done = d.downloaded || 0;
      const pct = total ? Math.min(100, done / total * 100) : 0;
      bar.style.width = (total ? pct : 8) + '%';
      prog.textContent = mb(done) + (total ? ' / ' + mb(total) : '');
      if (d.status === 'downloading' && d.speed) s.textContent = mb(d.speed) + '/s';
      if (d.status === 'done') {
        item.classList.add('done');
        bar.style.width = '100%';
        prog.textContent = mb(d.total || done);
        s.textContent = '完成';
        const a = document.createElement('a');
        a.className = 'dl-save'; a.href = `/api/file/${id}`; a.textContent = '↓ 保存到本地';
        a.setAttribute('download', '');
        item.appendChild(a);
        es.close(); if (btn) btn.classList.remove('busy');
        toast('下载完成：' + (d.name || ''));
      }
    },
    onerror() { es.close(); if (btn) btn.classList.remove('busy'); },
  });
}
function mb(b) { return (b / 1048576).toFixed(1) + 'MB'; }

/* ------------------------------------------------------------------ */
/* misc                                                                */
/* ------------------------------------------------------------------ */
let toastTimer = null;
function toast(msg) {
  // v8.1: never surface errors/exceptions in the UI
  if (/失败|中断|失效|找不到|无法|错误|error/i.test(String(msg))) return;
  const el = $('#toast'); el.textContent = msg; el.classList.add('show');
  clearTimeout(toastTimer); toastTimer = setTimeout(() => el.classList.remove('show'), 2600);
}
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    if (!$('#importModal').hidden) { closeImport(); return; }
  }
  if (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA') return;
  if (e.code === 'Space') { e.preventDefault(); $('#playBtn').click(); }
  if (e.code === 'ArrowRight' && e.altKey) step(1);
  if (e.code === 'ArrowLeft' && e.altKey) step(-1);
});

/* ------------------------------------------------------------------ */
/* playlist import: netease link / pasted list / file                  */
/* ------------------------------------------------------------------ */
let pl = null;   // { jobId, total, matched, rows[], order[], es, page }
const PL_PAGE_SIZE = 50;

/* 歌单分页（v4.6）：歌单最多 300 行，一次全渲染又长又卡。行一直留在
   DOM 里（匹配流就地填充），分页只是按当前 DOM 顺序切一页显示；
   已匹配的行仍会升到最前面。只在歌单模式下生效，搜索 / 本地库不受影响。 */
function applyPlaylistPage() {
  const pager = $('#plPager');
  if (!pl) { pager.hidden = true; return; }
  const rows = [...$('#results').children];
  const total = rows.length;
  const pages = Math.max(1, Math.ceil(total / PL_PAGE_SIZE));
  if (pl.page >= pages) pl.page = pages - 1;
  if (pl.page < 0) pl.page = 0;
  const start = pl.page * PL_PAGE_SIZE;
  rows.forEach((li, i) => { li.style.display = (i >= start && i < start + PL_PAGE_SIZE) ? '' : 'none'; });
  pager.hidden = total <= PL_PAGE_SIZE;
  if (pager.hidden) return;
  const sig = `${pages}:${pl.page}`;
  if (pl._pagerSig !== sig) {
    pl._pagerSig = sig;
    const nums = $('#plPages');
    nums.innerHTML = '';
    for (let p = 0; p < pages; p++) {
      const b = document.createElement('button');
      b.type = 'button';
      b.textContent = String(p + 1);
      b.className = 'pg-num' + (p === pl.page ? ' on' : '');
      b.onclick = () => { pl.page = p; applyPlaylistPage(); scrollResultsTop(); };
      nums.appendChild(b);
    }
  }
  $('#plPrev').disabled = pl.page === 0;
  $('#plNext').disabled = pl.page >= pages - 1;
  const shown = Math.min(PL_PAGE_SIZE, total - start);
  $('#plPageInfo').textContent = `第 ${pl.page + 1} / ${pages} 页 · 本页 ${shown} 首 · 共 ${total} 首`;
}

function scrollResultsTop() {
  const wrap = document.querySelector('.results-wrap');
  if (wrap) wrap.scrollTo({ top: 0, behavior: 'smooth' });
}

function gotoPlaylistPage(delta) {
  if (!pl) return;
  pl.page = Math.max(0, pl.page + delta);
  applyPlaylistPage();
  scrollResultsTop();
}

$('#plPrev').onclick = () => gotoPlaylistPage(-1);
$('#plNext').onclick = () => gotoPlaylistPage(1);

function openImport() {
  const note = $('#importNote');
  note.textContent = '';
  note.classList.remove('ok');
  $('#importModal').hidden = false;
  loadHistory();
  setTimeout(() => $('#importText').focus(), 40);
}
function closeImport() {
  $('#importModal').hidden = true;
  $('#importGo').disabled = false;
}

$('#importBtn').onclick = openImport;
$('#importClose').onclick = closeImport;
$('#importCancel').onclick = closeImport;
$('#importModal').onclick = (e) => { if (e.target.id === 'importModal') closeImport(); };

$('#importFile').onchange = async (e) => {
  const f = e.target.files[0];
  if (!f) return;
  $('#importText').value = await f.text();
  $('#importFileName').textContent = `${f.name} · ${(f.size / 1024).toFixed(1)} KB`;
  const note = $('#importNote');
  note.textContent = '';
  note.classList.remove('ok');
};

$('#importGo').onclick = async () => {
  const text = $('#importText').value.trim();
  const note = $('#importNote');
  note.classList.remove('ok');
  if (!text) { note.textContent = '请先粘贴链接或曲目列表'; return; }
  const btn = $('#importGo');
  btn.disabled = true;
  note.textContent = '正在解析…';
  try {
    const res = await fetch('/api/playlist/import', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text,
        // v4.3: sources are auto-selected server-side
        limit: Number($('#importLimit').value) || 0
      })
    });
    const data = await res.json();
    if (!res.ok) { note.textContent = data.error || '导入失败'; btn.disabled = false; return; }
    closeImport();
    if (data.duplicate) { openExistingPlaylist(data); return; }
    startPlaylist(data);
  } catch (err) {
    note.textContent = '导入失败：' + err.message;
    btn.disabled = false;
  }
};

function pendingRow(e) {
  const li = document.createElement('li');
  li.className = 'row pending';
  li.dataset.idx = e.index;
  li.innerHTML = `
    <div class="r-cover"><span class="ph">…</span></div>
    <div class="r-title">
      <div class="name">${esc(e.title)}</div>
      <div class="artist">${esc(e.artist) || '—'}</div>
    </div>
    <div class="r-album">—</div>
    <div class="r-dur">—</div>
    <div class="r-size">—</div>
    <div class="r-src"><span class="tag wait">待匹配</span></div>
    <div class="r-act"></div>`;
  return li;
}

/* duplicate import: open the stored playlist as-is — no new match job,
   no re-parsing. Matched songs are playable straight from the library;
   the rest stay un-found until 历史导入 → 重新匹配 continues them. */
function openExistingPlaylist(data) {
  exitPlaylist();
  hideLibrary();
  if (searchES) { searchES.close(); searchES = null; }

  tracks.clear();
  queue = [];
  $('#results').innerHTML = '';
  $('#placeholder').hidden = true;
  $('#resultsHead').hidden = false;
  $('#searchHead').hidden = true;

  $('#plBar').hidden = false;
  $('#plName').textContent = data.name || '导入的歌单';
  $('#plName').title = data.name || '';
  $('#plStat').textContent = `已匹配 ${data.matched} / ${data.total}（歌单已存在，未重新解析）`;
  $('#plPlayAll').disabled = true;
  $('#plStop').disabled = true;
  $('#plResume').hidden = true;

  pl = { jobId: null, playlist_id: data.playlist_id, total: data.total,
         matched: data.matched, rows: new Array(data.total),
         order: new Array(data.total), es: null, page: 0,
         finished: true, cancelled: false };

  data.entries.forEach((e, i) => {
    const li = pendingRow(e);
    $('#results').appendChild(li);
    pl.rows[e.index] = li;
    const t = data.tracks && data.tracks[i];
    if (t) {
      tracks.set(t.token, t);
      pl.order[e.index] = t.token;
      fillRow(li, t);
      const firstUnresolved = $('#results').querySelector('.row.pending, .row.miss');
      /* v8.0: keep playlist order, matched rows stay in place */
    } else {
      li.classList.add('miss');
      li.querySelector('.r-src').innerHTML = '<span class="tag miss">未找到</span>';
    }
  });

  queue = pl.order.filter(Boolean);
  $('#plPlayAll').disabled = queue.length === 0;
  if (data.warnings && data.warnings.length) toast(data.warnings.join('；'));
  toast(`歌单已存在：${data.matched}/${data.total} 首可播放，未重新解析`);
  applyPlaylistPage();
}

function startPlaylist(data) {
  exitPlaylist();
  hideLibrary();
  if (searchES) { searchES.close(); searchES = null; }

  tracks.clear();
  queue = [];
  $('#results').innerHTML = '';
  $('#placeholder').hidden = true;
  $('#resultsHead').hidden = false;
  $('#searchHead').hidden = true;

  $('#plBar').hidden = false;
  $('#plName').textContent = data.name || '导入的歌单';
  $('#plName').title = data.name || '';
  $('#plStat').textContent = `匹配中 0 / ${data.total}`;
  $('#plPlayAll').disabled = true;
  $('#plStop').hidden = false; $('#plStop').disabled = false;

  pl = { jobId: data.job_id, total: data.total, matched: 0,
         rows: new Array(data.total), order: new Array(data.total), es: null,
         finished: false, cancelled: false, page: 0 };

  data.entries.forEach((e) => {
    const li = pendingRow(e);
    $('#results').appendChild(li);
    pl.rows[e.index] = li;
  });
  applyPlaylistPage();

  if (data.warnings && data.warnings.length) toast(data.warnings.join('；'));

  connectMatchStream(0);
}

/* open (or re-open) the match stream for the current playlist.
   A dropped stream (proxy timeout, iOS backgrounding the tab) is retried
   3 times; the server replays library hits instantly, so songs matched
   before the drop come back in seconds. After that, a 继续匹配 button
   lets the user resume manually. */
function connectMatchStream(attempt) {
  if (!pl || pl.finished || pl.cancelled) return;
  const jobId = pl.jobId;
  const drop = () => {
    if (!(pl && pl.es === es)) return;
    es.close(); pl.es = null;
    if (pl.finished || pl.cancelled) return;
    if (attempt < 3) {
      $('#plStat').textContent = `匹配中 ${pl.matched} / ${pl.total}（连接中断，正在重连…）`;
      setTimeout(() => { if (pl && !pl.finished && !pl.cancelled) connectMatchStream(attempt + 1); }, 2000 * (attempt + 1));
    } else {
      $('#plStat').textContent = `匹配中 ${pl.matched} / ${pl.total}（连接中断）`;
      $('#plResume').hidden = false;
      toast('匹配连接中断，已匹配的歌已入库，点「继续匹配」可接着跑');
    }
  };
  const es = openSSE(`/api/playlist/${jobId}/stream`, {
    item(d) {
      const li = pl && pl.rows[d.index];
      if (!li) return;
      if (d.status === 'matched') {
        const t = d.track;
        tracks.set(t.token, t);
        pl.order[d.index] = t.token;
        fillRow(li, t);
        // matched first: lift the row above pending / missed ones, so the
        // playable songs are always at the top while the rest still match
        const firstUnresolved = $('#results').querySelector('.row.pending, .row.miss');
        /* v8.0: keep playlist order, matched rows stay in place */
      } else {
        li.classList.add('miss');
        li.querySelector('.r-src').innerHTML = '<span class="tag miss">未找到</span>';
      }
      pl.matched = d.matched;
      queue = pl.order.filter(Boolean);
      $('#plStat').textContent = `匹配中 ${d.matched} / ${d.total}`;
      $('#plPlayAll').disabled = queue.length === 0;
      applyPlaylistPage();
    },
    progress(d) {
      // heartbeat while slow sources are being worked through
      if (pl) $('#plStat').textContent = `匹配中 ${d.matched} / ${d.total}（已处理 ${d.done} 首…）`;
    },
    done(d) {
      es.close();
      if (pl) { pl.es = null; pl.finished = true; }
      $('#plResume').hidden = true;
      $('#plStop').disabled = true;
      $('#plStat').textContent = `已匹配 ${d.matched} / ${d.total}`;
      applyPlaylistPage();
      toast(d.matched ? `歌单就绪：${d.matched}/${d.total} 首可播放`
                      : '没有匹配到可播放曲目，换几个音源再试');
    },
    onerror() { drop(); },
    eof() { drop(); },
  });
  pl.es = es;
}

function exitPlaylist() {
  if (pl) {
    pl.cancelled = true;
    if (pl.es) pl.es.close();
    if (pl.jobId) {
      try { fetch(`/api/playlist/${pl.jobId}/cancel`, { method: 'POST' }); } catch { /* ignore */ }
    }
  }
  pl = null;
  $('#plBar').hidden = true;
  $('#plResume').hidden = true;
  $('#plStop').hidden = false; $('#plStop').disabled = false;
  // leave no hidden rows behind for the next view (search / library
  // clear #results themselves, but the empty placeholder view does not)
  $('#plPager').hidden = true;
  [...$('#results').children].forEach((li) => { li.style.display = ''; });
}

$('#plPlayAll').onclick = () => {
  if (!pl) return;
  const list = pl.order.filter(Boolean);
  if (!list.length) return;
  queue = list.slice();
  play(queue[0]);
};

$('#plStop').onclick = () => {
  if (!pl) return;
  pl.cancelled = true;
  $('#plResume').hidden = true;
  if (pl.es) { pl.es.close(); pl.es = null; }
  if (pl.jobId) fetch(`/api/playlist/${pl.jobId}/cancel`, { method: 'POST' }).catch(() => {});
  $('#plStop').disabled = true;
  $('#plStat').textContent = `已停止（${pl.matched}/${pl.total}）`;
};

$('#plResume').onclick = () => {
  if (!pl) return;
  $('#plResume').hidden = true;
  connectMatchStream(0);
};

$('#plClose').onclick = () => exitPlaylist();


/* ------------------------------------------------------------------ */
/* local offline library                                               */
/* ------------------------------------------------------------------ */
let libMode = false;
let libRows = [];
let libTotal = 0;
const libTokens = new Map(); // library id -> fresh play token

async function pollResolve(jobId) {
  // v4.3: short polls (<2s each) instead of one long request, so the
  // InstaBox proxy (~21s) can never cut the wait short.
  for (let i = 0; i < 40; i++) {
    await new Promise(r => setTimeout(r, 2000));
    try {
      const res = await fetch(`/api/resolve/${jobId}`);
      const data = await res.json().catch(() => ({}));
      if (res.status === 200 && data.token) return data;
      if (res.status !== 202) return null;
    } catch { return null; }
  }
  return null;
}

async function ensureLibToken(id) {
  if (libTokens.has(id)) return libTokens.get(id);
  const res = await fetch(`/api/library/${id}/play`, { method: 'POST' });
  const data = await res.json().catch(() => ({}));
  if (res.status === 202 && data.job_id) {
    // stored link is dead: the server is re-matching in the background
    toast('链接已失效，正在后台重新解析…');
    const done = await pollResolve(data.job_id);
    if (!done) { toast('暂时找不到这首歌的完整版'); return null; }
    tracks.set(done.token, done.track);
    libTokens.set(id, done.token);
    return done.token;
  }
  if (!res.ok) { toast(data.error || '播放失败'); return null; }
  tracks.set(data.token, data.track);
  libTokens.set(id, data.token);
  if (data.healing) {
    // playing the preview now; when the background heal finds the full
    // recording, swap the token in and tell the user — no re-tap needed.
    pollResolve(data.healing).then(done => {
      if (!done || done.preview_only) return;
      tracks.set(done.token, done.track);
      libTokens.set(id, done.token);
      toast('已找到完整版，下次播放自动用完整版');
    });
  }
  return data.token;
}

function libRowInner(t) {
  const cover = `<img src="/api/library/${t.libId}/cover" loading="lazy" onerror="this.style.display='none';this.nextElementSibling.style.display='grid'"><span class="ph" style="display:none">♪</span>`;
  return `
    <div class="r-cover">
      ${cover}
      <span class="eq"><i></i><i></i><i></i></span>
    </div>
    <div class="r-title">
      <div class="name">${esc(t.song_name)}</div>
      <div class="artist">${esc(t.singers)}${t.album ? ' - ' + esc(t.album) : ''}</div>
    </div>
    <div class="r-album">${esc(t.album) || '—'}</div>
    <div class="r-dur">${esc(t.duration) || '—'}</div>
    <div class="r-size ${t.lossless ? 'lossless' : ''}">${esc(t.file_size) || '—'}</div>
    <div class="r-src">${t.preview_only ? '<span class="tag preview" title="这个音源只有约30秒试听，不是完整版">仅试听</span>' : ''}</div>
    <div class="r-act">
      <button class="a-play" title="播放">${ICON_PLAY}</button>
      <button class="a-dl" title="下载">${ICON_DL}</button>
      <button class="a-del" title="移出本地库">✕</button>
    </div>`;
}

function wireLibRow(li, t) {
  const id = t.libId;
  li.querySelector('.a-play').onclick = async (e) => {
    e.stopPropagation();
    const tok = await ensureLibToken(id);
    if (tok) { li.dataset.token = tok; play(tok); }
  };
  li.querySelector('.a-dl').onclick = async (e) => {
    e.stopPropagation();
    const tok = await ensureLibToken(id);
    if (tok) { li.dataset.token = tok; startDownload(tok, e.currentTarget); }
  };
  li.querySelector('.a-del').onclick = async (e) => {
    e.stopPropagation();
    const res = await fetch(`/api/library/${id}`, { method: 'DELETE' });
    if (res.ok) { li.remove(); libTokens.delete(id); updateLibStat(-1); }
  };
  li.onclick = async () => {
    const tok = await ensureLibToken(id);
    if (tok) { li.dataset.token = tok; play(tok); }
  };
}

function renderLibRows(list) {
  const ul = $('#results');
  ul.innerHTML = '';
  list.forEach((row) => {
    const t = { libId: row.id, song_name: row.title, singers: row.artist,
      album: row.album, duration: row.duration, file_size: row.file_size,
      cover_url: row.cover_url,
      lossless: !!row.lossless, preview_only: !!row.preview_only };
    const li = document.createElement('li');
    li.className = 'row';
    li.dataset.libid = row.id;
    li.innerHTML = libRowInner(t);
    wireLibRow(li, t);
    ul.appendChild(li);
  });
  updateLibStat();
}

function updateLibStat(delta) {
  if (typeof delta === 'number') libTotal = Math.max(0, libTotal + delta);
  const shown = document.querySelectorAll('#results .row').length;
  $('#libStat').textContent = `共 ${libTotal} 首${shown !== libTotal ? ` · 显示 ${shown} 首` : ''}`;
}

async function showLibrary() {
  exitPlaylist();
  if (searchES) { searchES.close(); searchES = null; }
  libMode = true;
  tracks.clear(); queue = [];
  $('#results').innerHTML = '';
  $('#placeholder').hidden = true;
  $('#resultsHead').hidden = false;
  $('#searchHead').hidden = true;
  $('#plBar').hidden = true;
  $('#libBar').hidden = false;
  $('#libFilter').value = '';
  const res = await fetch('/api/library?limit=500').then((r) => r.json()).catch(() => null);
  if (!res) { toast('本地库读取失败'); return; }
  libRows = res.tracks || [];
  libTotal = res.total || 0;
  renderLibRows(libRows);
}

function hideLibrary() {
  if (!libMode) return;
  libMode = false;
  $('#libBar').hidden = true;
  $('#results').innerHTML = '';
  $('#resultsHead').hidden = true;
  $('#placeholder').hidden = false;
}

$('#libBtn').onclick = showLibrary;
$('#logoutBtn').onclick = () => {
  // v4.9: don't await the server — navigate at once. Awaiting the POST
  // stalled the button for seconds whenever search/match streams and the
  // audio proxy held the browser's per-host connections; keepalive lets
  // the POST still complete as the page unloads.
  try { fetch('/api/logout', { method: 'POST', keepalive: true }).catch(() => {}); } catch { /* ignore */ }
  location.href = '/login';
};
$('#libClose').onclick = hideLibrary;
$('#libFilter').oninput = () => {
  const q = $('#libFilter').value.trim().toLowerCase();
  renderLibRows(!q ? libRows : libRows.filter((r) =>
    (`${r.title} ${r.artist}`).toLowerCase().includes(q)));
};

/* ------------------------------------------------------------------ */
/* imported playlist history (per account)                             */
/* ------------------------------------------------------------------ */
const fmtHistDate = (ts) => {
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
};

async function loadHistory() {
  const wrap = $('#historyWrap');
  const list = $('#historyList');
  list.innerHTML = '<li class="history-empty">加载中…</li>';
  wrap.hidden = false;
  const res = await fetch('/api/playlists').then((r) => r.json()).catch(() => null);
  if (!res || !res.playlists) { list.innerHTML = '<li class="history-empty">还没有歌单</li>'; return; }
  const rows = res.playlists;
  $('#historyCount').textContent = rows.length ? `（${rows.length}）` : '';
  if (!rows.length) { list.innerHTML = '<li class="history-empty">还没有导入记录，导入一次歌单后会出现在这里</li>'; return; }
  list.innerHTML = '';
  rows.forEach((r) => {
    const li = document.createElement('li');
    li.className = 'history-item';
    li.innerHTML = `
      <div class="history-main">
        <div class="history-name">${esc(r.name)}</div>
        <div class="history-meta">${r.matched} / ${r.total} 首 · ${fmtHistDate(r.updated_at || r.created_at)}</div>
      </div>
      <button type="button" class="history-rematch">重新匹配</button>
      <button type="button" class="history-del" title="删除这个歌单">删除</button>`;
    li.querySelector('.history-rematch').onclick = async () => {
      const data = await fetch(`/api/playlists/${r.id}/rematch`, { method: 'POST' }).then((x) => x.json()).catch(() => null);
      if (!data || !data.job_id) { toast('重新匹配失败'); return; }
      closeImport();
      startPlaylist(data);
    };
    li.querySelector('.history-del').onclick = async () => {
      if (!confirm(`删除歌单「${r.name}」？`)) return;
      const ok = await fetch(`/api/playlists/${r.id}`, { method: 'DELETE' }).then((x) => x.ok).catch(() => false);
      if (ok) loadHistory();
    };
    li.querySelector('.history-main').onclick = () => li.querySelector('.history-rematch').click();
    list.appendChild(li);
  });
}


/* v7.7: seek -15s / +15s buttons (player + lyrics) */
document.querySelectorAll('.seek-btn').forEach((b) => {
  b.addEventListener('click', () => {
    if (!audio.duration) return;
    audio.currentTime = Math.min(audio.duration, Math.max(0, audio.currentTime + Number(b.dataset.seek)));
  });
});


/* v7.9: buffered progress (gray) under played progress (red) */
function syncBuffered() {
  const a0 = document.getElementById('seekBuffered');
  const b0 = document.getElementById('lyrSeekBuffered');
  if (!audio.duration || !audio.buffered.length) {
    if (a0) a0.style.width = '0%';
    if (b0) b0.style.width = '0%';
    return;
  }
  let end = 0;
  for (let i = 0; i < audio.buffered.length; i++) {
    if (audio.buffered.start(i) <= audio.currentTime + 0.5) {
      end = Math.max(end, audio.buffered.end(i));
    }
  }
  const p = Math.min(100, end / audio.duration * 100) + '%';
  const a = document.getElementById('seekBuffered');
  const b = document.getElementById('lyrSeekBuffered');
  if (a) a.style.width = p;
  if (b) b.style.width = p;
}
audio.addEventListener('progress', syncBuffered);
audio.addEventListener('loadstart', syncBuffered);
audio.addEventListener('emptied', syncBuffered);
audio.addEventListener('timeupdate', syncBuffered);
audio.addEventListener('loadedmetadata', syncBuffered);


/* v8.2: NetEase-style search page pagination, 10 per page */
let searchPage = 0;
const SEARCH_PAGE_SIZE = 10;
function applySearchPage() {
  const rows = [...document.querySelectorAll('#results .row')];
  const inPlaylist = !!document.querySelector('#plBar:not([hidden])');
  const pager = document.getElementById('searchPager');
  if (!pager) return;
  if (inPlaylist || rows.length <= SEARCH_PAGE_SIZE) {
    pager.hidden = inPlaylist || rows.length === 0;
    if (inPlaylist) return;
    rows.forEach(r => r.style.display = '');
    if (rows.length) renderSearchPager(1, rows.length);
    return;
  }
  const pages = Math.ceil(rows.length / SEARCH_PAGE_SIZE);
  searchPage = Math.min(searchPage, pages - 1);
  rows.forEach((r, i) => r.style.display =
    (i >= searchPage * SEARCH_PAGE_SIZE && i < (searchPage + 1) * SEARCH_PAGE_SIZE) ? '' : 'none');
  pager.hidden = false;
  renderSearchPager(pages, rows.length);
}
function renderSearchPager(pages, total) {
  const info = document.getElementById('searchPageInfo');
  const nums = document.getElementById('searchPages');
  if (info) info.textContent = `第 ${searchPage + 1}/${pages} 页 · 共 ${total} 首`;
  if (nums) nums.innerHTML = Array.from({length: pages}, (_, i) =>
    `<button type="button" data-page="${i}" class="${i === searchPage ? 'on' : ''}">${i + 1}</button>`).join('');
  document.getElementById('searchPrev').disabled = searchPage === 0;
  document.getElementById('searchNext').disabled = searchPage >= pages - 1;
}
document.getElementById('searchPrev').onclick = () => { if (searchPage > 0) { searchPage--; applySearchPage(); } };
document.getElementById('searchNext').onclick = () => { searchPage++; applySearchPage(); };
document.getElementById('searchPages').onclick = (e) => {
  const b = e.target.closest('button[data-page]');
  if (b) { searchPage = Number(b.dataset.page); applySearchPage(); }
};


/* v8.4: NetEase-style nav */
document.querySelectorAll('.mainnav button').forEach((b) => {
  b.onclick = async () => {
    document.querySelectorAll('.mainnav button').forEach(x => x.classList.toggle('on', x === b));
    const nav = b.dataset.nav;
    if (nav === 'discover') { openDiscover(); }
    if (nav === 'mine') { openMyMusic(); }
    if (nav === 'downloads') { loadDlHistory(); document.getElementById('dlDrawer').classList.add('open'); }
    if (nav === 'hot') { openToplist(); return; }
    if (false) {
      const data = await fetch('/api/hot?chart=hot').then(r => r.json()).catch(() => null);
      if (!data || !data.entries) return;
      exitPlaylist();
      tracks.clear(); queue = [];
      const ul = document.getElementById('results');
      ul.innerHTML = '';
      document.getElementById('placeholder').hidden = true;
      document.getElementById('resultsHead').hidden = false;
      const head = document.getElementById('searchHead');
      head.hidden = false;
      document.getElementById('searchCount').textContent = `${data.name} · 共 ${data.entries.length} 首（网易云同步）`;
      data.entries.forEach((e, i) => {
        const li = document.createElement('li');
        li.className = 'row hot-row';
        li.innerHTML = `<div class="r-cover"><span class="ph">${i + 1}</span></div>
          <div class="r-title"><div class="name">${esc(e.title)}</div><div class="artist">${esc(e.artist)}</div></div>
          <div class="r-album"></div><div class="r-dur">${e.duration_ms ? fmt(e.duration_ms / 1000) : ''}</div>
          <div class="r-size"></div><div class="r-src"><span class="tag src">网易云榜单</span></div><div class="r-act"></div>`;
        li.onclick = () => {
          document.getElementById('searchInput').value = `${e.title} ${e.artist}`;
          document.getElementById('searchForm').requestSubmit();
        };
        ul.appendChild(li);
      });
      searchPage = 0; applySearchPage();
    }
  };
});


/* v8.8: one-time invite code, one per user */
async function showInvite(regenerate) {
  const d = await fetch('/api/invite/create', { method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ regenerate: !!regenerate }) }).then(r => r.json()).catch(() => null);
  if (!d || !d.code) return;
  document.getElementById('inviteLink').value = `${location.origin}/login?invite=${d.code}`;
  document.getElementById('inviteCodeText').textContent = d.code;
  document.getElementById('inviteModal').hidden = false;
}
document.getElementById('inviteBtn').onclick = () => showInvite(false);
document.getElementById('inviteClose').onclick = () => document.getElementById('inviteModal').hidden = true;
document.getElementById('inviteRegen').onclick = (e) => { e.preventDefault(); showInvite(true); };
document.getElementById('inviteCopy').onclick = async (e) => {
  const input = document.getElementById('inviteLink');
  input.select();
  try { await navigator.clipboard.writeText(input.value); } catch { document.execCommand('copy'); }
  e.target.textContent = '已复制';
  setTimeout(() => e.target.textContent = '复制链接', 1500);
};


/* v9.0: My Music - imported playlists sidebar */
async function openMyMusic() {
  const panel = document.getElementById('myMusicPanel');
  panel.classList.add('open');
  const list = document.getElementById('myMusicList');
  const cached = JSON.parse(localStorage.getItem('myPlaylists') || '[]');
  renderMyMusic(cached, panel, list);
  const res = await fetch('/api/playlists').then(r => r.json()).catch(() => null);
  const rows = (res && res.playlists) || cached;
  localStorage.setItem('myPlaylists', JSON.stringify(rows));
  renderMyMusic(rows, panel, list);
  return;
}

function renderMyMusic(rows, panel, list) {
  if (!rows.length) { list.innerHTML = '<li class="history-empty">还没有导入歌单，点「+ 导入」添加</li>'; return; }
  list.innerHTML = '';
  rows.forEach((r, i) => {
    const li = document.createElement('li');
    li.className = 'mymusic-item';
    li.innerHTML = `<div class="mymusic-cover">${i + 1}</div>
      <div class="history-main"><div class="history-name">${esc(r.name)}</div>
      <div class="history-meta">${r.matched} / ${r.total} 首</div></div>
      <button type="button" class="history-del">删除</button>`;
    li.querySelector('.history-main').onclick = async () => {
      const data = await fetch(`/api/playlists/${r.id}/rematch`, { method: 'POST' }).then(x => x.json()).catch(() => null);
      if (data && data.job_id) { panel.classList.remove('open'); startPlaylist(data); }
    };
    li.querySelector('.history-del').onclick = async (e) => {
      e.stopPropagation();
      if (!confirm(`删除歌单「${r.name}」？`)) return;
      await fetch(`/api/playlists/${r.id}`, { method: 'DELETE' }).catch(() => null);
      openMyMusic();
    };
    list.appendChild(li);
  });
}
document.getElementById('myMusicClose').onclick = () => document.getElementById('myMusicPanel').classList.remove('open');
document.getElementById('myMusicImport').onclick = () => {
  document.getElementById('myMusicPanel').classList.remove('open');
  document.getElementById('importBtn').click();
};


/* v9.1: download whole playlist */
document.getElementById('plDownloadAll').onclick = async (e) => {
  const btn = e.target;
  const rows = [...document.querySelectorAll('#results .track[data-token]')];
  if (!rows.length) { toast('还没有可下载的歌曲'); return; }
  btn.disabled = true;
  let done = 0;
  for (const row of rows) {
    const token = row.dataset.token;
    const a = document.createElement('a');
    a.href = `/api/download/${token}`;
    a.download = '';
    document.body.appendChild(a); a.click(); a.remove();
    done++;
    btn.textContent = `下载中 ${done}/${rows.length}`;
    await new Promise(r => setTimeout(r, 800));
  }
  btn.textContent = '下载整个歌单';
  btn.disabled = false;
  toast(`已开始下载 ${done} 首`);
};

/* v9.2: avatar menu, profile, user admin */
(async () => {
  const me = await fetch('/api/me').then(r => r.json()).catch(() => null);
  if (!me || !me.user) return;
  document.getElementById('avatarBtn').textContent = (me.nickname || me.user).slice(0, 1).toUpperCase();
  document.getElementById('menuNickname').textContent = me.nickname;
  document.getElementById('menuUser').textContent = '@' + me.user + (me.admin ? ' · 管理员' : '');
  document.getElementById('menuAdmin').hidden = !me.admin;
})();
document.getElementById('avatarBtn').onclick = (e) => {
  e.stopPropagation();
  const m = document.getElementById('userMenu');
  m.hidden = !m.hidden;
};
document.addEventListener('click', () => document.getElementById('userMenu').hidden = true);
document.querySelectorAll('[data-menu]').forEach(b => b.onclick = async () => {
  document.getElementById('userMenu').hidden = true;
  const k = b.dataset.menu;
  if (k === 'import') document.getElementById('importBtn').click();
  if (k === 'library') document.getElementById('libBtn').click();
  if (k === 'invite') document.getElementById('inviteBtn').click();
  if (k === 'logout') document.getElementById('logoutBtn').click();
  if (k === 'profile') {
    const nick = prompt('昵称', document.getElementById('menuNickname').textContent);
    if (nick) {
      await fetch('/api/profile', { method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({ nickname: nick }) });
      location.reload();
    }
  }
  if (k === 'admin') openAdmin();
  if (k === 'password') {
    const old = prompt('当前密码');
    if (!old) return;
    const nw = prompt('新密码（至少 6 位）');
    if (!nw) return;
    const r = await fetch('/api/password', { method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ old, new: nw }) }).then(x => x.json()).catch(() => null);
    toast(r && r.ok ? '密码已修改' : (r && r.error) || '修改失败');
  }
});


/* v9.3: Discover - synced from NetEase */
async function openDiscover() {
  exitPlaylist();
  const box = document.getElementById('discover');
  document.getElementById('results').innerHTML = '';
  document.getElementById('searchHead').hidden = true;
  document.getElementById('placeholder').hidden = true;
  box.hidden = false;
  showSubbar('recommend');
  box.innerHTML = '<p class="modal-hint">同步网易云发现页…</p>';
  const d = await fetch('/api/discover').then(r => r.json()).catch(() => null);
  if (!d || (!d.playlists.length && !d.songs.length)) {
    box.innerHTML = '<p class="modal-hint">同步失败，稍后再试</p>'; return;
  }
  let html = '<h3 class="disc-title">热门推荐</h3><div class="disc-grid">';
  d.playlists.forEach(pl => {
    html += `<div class="disc-card" data-plid="${pl.id}">
      <img src="${pl.cover}?param=200y200" alt="" loading="lazy">
      <div class="disc-name">${esc(pl.name)}</div>
      <div class="disc-meta">${pl.count || ''} 首</div></div>`;
  });
  html += '</div><h3 class="disc-title">新歌速递</h3><ul class="disc-songs">';
  d.songs.forEach(t => {
    html += `<li data-q="${esc(t.title + ' ' + t.artist)}">
      <img src="${t.cover}?param=80y80" alt="" loading="lazy">
      <div><div>${esc(t.title)}</div><div class="disc-meta">${esc(t.artist)}</div></div></li>`;
  });
  box.innerHTML = html + '</ul>';
  box.querySelectorAll('.disc-card').forEach(c => c.onclick = async () => {
    box.hidden = true;
    const data = await fetch('/api/playlist/import', { method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ text: `https://music.163.com/playlist?id=${c.dataset.plid}` })
    }).then(r => r.json()).catch(() => null);
    if (data && data.job_id) startPlaylist(data);
  });
  box.querySelectorAll('.disc-songs li').forEach(li => li.onclick = () => {
    box.hidden = true;
    document.getElementById('searchInput').value = li.dataset.q;
    document.getElementById('searchForm').requestSubmit();
  });
}


/* v9.4: Toplist synced from NetEase */
async function openToplist() {
  exitPlaylist();
  const box = document.getElementById('discover');
  document.getElementById('results').innerHTML = '';
  document.getElementById('searchHead').hidden = true;
  document.getElementById('placeholder').hidden = true;
  box.hidden = false;
  showSubbar('toplist');
  box.innerHTML = '<p class="modal-hint">同步网易云排行榜…</p>';
  const d = await fetch('/api/toplist').then(r => r.json()).catch(() => null);
  if (!d || !d.charts.length) { box.innerHTML = '<p class="modal-hint">同步失败，稍后再试</p>'; return; }
  box.innerHTML = '<h3 class="disc-title">云音乐榜单</h3><div class="disc-grid">' +
    d.charts.map(c => `<div class="disc-card" data-plid="${c.id}">
      <img src="${c.cover}?param=200y200" alt="" loading="lazy">
      <div class="disc-name">${esc(c.name)}</div>
      <div class="disc-meta">${esc(c.update || '')}</div></div>`).join('') + '</div>';
  box.querySelectorAll('.disc-card').forEach(c => c.onclick = async () => {
    box.hidden = true;
    const data = await fetch('/api/playlist/import', { method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ text: `https://music.163.com/playlist?id=${c.dataset.plid}` })
    }).then(r => r.json()).catch(() => null);
    if (data && data.job_id) startPlaylist(data);
  });
}


/* v9.5: user admin modal */
async function openAdmin() {
  const modal = document.getElementById('adminModal');
  const body = document.getElementById('adminBody');
  modal.hidden = false;
  body.innerHTML = '<p class="modal-hint">加载中…</p>';
  const d = await fetch('/api/admin/users').then(r => r.json()).catch(() => null);
  if (!d) { body.innerHTML = '<p class="modal-hint">读取失败</p>'; return; }
  let html = `<div class="admin-stats">
      <div class="admin-stat"><b>${d.admins.length}</b><span>管理员</span></div>
      <div class="admin-stat"><b>${d.users.length}</b><span>注册用户</span></div>
      <div class="admin-stat"><b>${d.admins.length + d.users.length}</b><span>总账号</span></div>
    </div>
    <input id="adminSearch" class="admin-search" placeholder="搜索用户…">
    <table class="admin-table"><thead><tr><th>用户</th><th>账号</th><th>角色</th><th style="text-align:right">操作</th></tr></thead><tbody>`;
  d.admins.forEach(a => {
    const rec = d.users.find(u => u.user === a);
    html += `<tr data-name="${esc(a)}"><td><div class="admin-user"><div class="admin-avatar">${esc(a.slice(0,1).toUpperCase())}</div>
      <b>${esc(rec ? rec.nickname : a)}</b></div></td><td class="admin-muted">@${esc(a)}</td>
      <td><span class="role-badge admin">管理员</span></td><td></td></tr>`;
  });
  d.users.filter(u => !d.admins.includes(u.user)).forEach(u => {
    html += `<tr data-name="${esc(u.user + ' ' + u.nickname)}"><td><div class="admin-user">
      <div class="admin-avatar gray">${esc((u.nickname || u.user).slice(0,1).toUpperCase())}</div>
      <b>${esc(u.nickname)}</b></div></td><td class="admin-muted">@${esc(u.user)}</td>
      <td><span class="role-badge">内测成员</span></td>
      <td style="text-align:right;white-space:nowrap">
        <button type="button" class="admin-btn" data-reset="${esc(u.user)}">重置密码</button>
        <button type="button" class="admin-btn danger" data-del="${esc(u.user)}">删除</button>
      </td></tr>`;
  });
  html += '</tbody></table>';
  body.innerHTML = html;
  document.getElementById('adminSearch').oninput = (e) => {
    const q = e.target.value.trim().toLowerCase();
    body.querySelectorAll('.admin-table tbody tr').forEach(tr => {
      tr.style.display = tr.dataset.name.toLowerCase().includes(q) ? '' : 'none';
    });
  };
  body.querySelectorAll('[data-del]').forEach(b => b.onclick = async () => {
    if (!confirm(`删除用户 ${b.dataset.del}？`)) return;
    await fetch(`/api/admin/users/${encodeURIComponent(b.dataset.del)}`, { method: 'DELETE' });
    openAdmin();
  });
  body.querySelectorAll('[data-reset]').forEach(b => b.onclick = async () => {
    if (!confirm(`把 ${b.dataset.reset} 的密码重置为 123456？`)) return;
    await fetch('/api/admin/reset', { method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ user: b.dataset.reset }) });
    toast('已重置为 123456');
  });
}
document.getElementById('adminClose').onclick = () => document.getElementById('adminModal').hidden = true;


/* v1.0.0.5: discover sub-navigation */
function discoverSubbar(active) {
  const tabs = [['recommend','推荐'],['toplist','排行榜'],['playlist','歌单'],['radio','播客'],['artist','歌手'],['album','新碟上架']];
  return '<div class="disc-subbar">' + tabs.map(([k, label]) =>
    `<button type="button" data-disc="${k}" class="${k === active ? 'on' : ''}">${label}</button>`).join('') + '</div>';
}
function wireDiscoverSubbar(box) {
  box.querySelectorAll('[data-disc]').forEach(b => b.onclick = () => {
    const k = b.dataset.disc;
    if (k === 'recommend') openDiscover();
    else if (k === 'toplist') openToplist();
    else openDiscoverSection(k);
  });
}
async function openDiscoverSection(section) {
  const box = document.getElementById('discover');
  box.hidden = false;
  showSubbar(section);
  box.innerHTML = '<p class="modal-hint">同步中…</p>';
  const d = await fetch(`/api/discover/${section}`).then(r => r.json()).catch(() => null);
  if (!d || !d.items.length) {
    box.innerHTML = '<p class="modal-hint">同步失败，稍后再试</p>';
    return;
  }
  box.innerHTML = '<div class="disc-grid" style="margin-top:18px">' +
    d.items.map(it => `<div class="disc-card" data-id="${it.id}" data-kind="${it.kind}" data-name="${esc(it.name)}">
      <img src="${it.cover}?param=200y200" alt="" loading="lazy">
      <div class="disc-name">${esc(it.name)}</div>
      <div class="disc-meta">${esc(it.meta || '')}</div></div>`).join('') + '</div>';
  box.querySelectorAll('.disc-card').forEach(c => c.onclick = async () => {
    if (c.dataset.kind === 'playlist') {
      box.hidden = true;
      const data = await fetch('/api/playlist/import', { method: 'POST',
        headers: {'Content-Type':'application/json'},
        body: JSON.stringify({ text: `https://music.163.com/playlist?id=${c.dataset.id}` })
      }).then(r => r.json()).catch(() => null);
      if (data && data.job_id) startPlaylist(data);
    } else {
      box.hidden = true;
      document.getElementById('searchInput').value = c.dataset.name;
      document.getElementById('searchForm').requestSubmit();
    }
  });
}


/* v1.0.0.6: persistent discover subbar */
function showSubbar(active) {
  const bar = document.getElementById('discSubbar');
  bar.innerHTML = discoverSubbar(active).replace('<div class="disc-subbar">', '').replace(/<\/div>$/, '');
  bar.hidden = false;
  wireDiscoverSubbar(bar);
}
document.querySelectorAll('.mainnav button').forEach(b => {
  b.addEventListener('click', () => {
    if (b.dataset.nav !== 'discover' && b.dataset.nav !== 'hot') {
      document.getElementById('discSubbar').hidden = true;
    }
  });
});
