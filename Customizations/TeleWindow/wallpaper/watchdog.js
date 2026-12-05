(() => {
  'use strict';

  const DEFAULT_STREAM_URL = 'https://www.youtube.com/watch?v=u7kCTaCX_J4';
  const WATCHDOG_INTERVAL_MS = 1500;
  const TINT_INTERVAL_MS = 30000;
  const FREEZE_THRESHOLD_MS = 6000;
  const SLOW_STALL_MS = 2500;
  const OFFLINE_STALL_MS = 12000;
  const STABLE_CUTBACK_MS = 12000;
  const SLEEP_GAP_MS = 8000;
  const STALL_WINDOW_MS = 25000;
  const CACHE_PREFETCH_MS = 15000;
  const SNAP_COOLDOWN_MS = 30000;
  const SEEK_GRACE_MS = 5000;
  const DAEMON_CACHE_URL = 'http://127.0.0.1:8765/api/stream/cache.mp4';

  const config = {
    streamUrl: DEFAULT_STREAM_URL,
    streamTimezone: 'Asia/Tokyo',
    maxDriftSec: 12,
    slowBufferSec: 25,
    overscalePercent: 104,
    muted: true,
    volume: 20,
    showAmbientThoughts: true,
    showDebugHud: false,
    testCloudsOverlay: false,
  };

  const dom = {
    inputShield: document.getElementById('input-shield'),
    curtain: document.getElementById('video-curtain'),
    cachePlayer: document.getElementById('cache-player'),
    cloudsOverlay: document.getElementById('clouds-overlay'),
    debugHud: document.getElementById('debug-hud'),
    hudState: document.getElementById('hud-state'),
    hudLatency: document.getElementById('hud-latency'),
    hudRecoveries: document.getElementById('hud-recoveries'),
    hudCloudTint: document.getElementById('hud-cloud-tint'),
  };

  let player = null;
  let currentVideoId = null;
  let apiLoading = false;
  let apiReady = false;
  let apiRetryTimer = null;

  let playbackState = 'INIT';
  let recoveries = 0;
  let reconnectAttempts = 0;
  let reconnectTimer = null;
  let offlineRecoveryTimer = null;

  let lastTickAt = Date.now();
  let lastObservedTime = 0;
  let lastProgressAt = Date.now();
  let bufferingStartedAt = 0;
  let lastStallAt = 0;
  let recentStallTimestamps = [];
  let consecutiveErrors = 0;
  let liveRefWallMs = 0;
  let liveRefMediaSec = 0;
  let lastSnapAt = 0;
  let programmaticSeekUntil = 0;
  let lastDriftSec = 0;
  let daemonAvailable = window.location.protocol.startsWith('http') && window.location.port === '8765';
  let cachedBlobUrl = null;
  let cachePrefetchTimer = null;
  let cloudTintLabel = 'DAY';

  function parseQueryOverrides() {
    const params = new URLSearchParams(window.location.search);
    const stream = params.get('stream') || params.get('streamUrl');
    if (stream) config.streamUrl = stream;

    const tz = params.get('tz') || params.get('streamTimezone');
    if (tz) config.streamTimezone = tz;

    const debug = params.get('debug');
    if (debug === '1' || debug === 'true') config.showDebugHud = true;

    const clouds = params.get('clouds');
    if (clouds === '1' || clouds === 'true') config.testCloudsOverlay = true;

    const drift = Number(params.get('maxDriftSec'));
    if (Number.isFinite(drift) && drift >= 5) config.maxDriftSec = drift;

    const slowBuf = Number(params.get('slowBufferSec'));
    if (Number.isFinite(slowBuf) && slowBuf >= 10) config.slowBufferSec = slowBuf;

    const overscale = Number(params.get('overscalePercent'));
    if (Number.isFinite(overscale) && overscale >= 100) config.overscalePercent = overscale;
  }

  function extractVideoId(input) {
    if (!input || typeof input !== 'string') return null;
    const trimmed = input.trim();
    if (/^[a-zA-Z0-9_-]{11}$/.test(trimmed)) {
      return trimmed;
    }

    let url;
    try {
      url = new URL(trimmed.includes('://') ? trimmed : `https://${trimmed}`);
    } catch {
      return null;
    }

    const host = url.hostname.replace(/^www\./, '').toLowerCase();
    if (host === 'youtu.be') {
      const candidate = url.pathname.split('/').filter(Boolean)[0] || '';
      return /^[a-zA-Z0-9_-]{11}$/.test(candidate) ? candidate : null;
    }

    if (host.endsWith('youtube.com') || host.endsWith('youtube-nocookie.com')) {
      const vParam = url.searchParams.get('v');
      if (vParam && /^[a-zA-Z0-9_-]{11}$/.test(vParam)) {
        return vParam;
      }

      const parts = url.pathname.split('/').filter(Boolean);
      if (parts.length >= 2 && ['live', 'embed', 'shorts', 'v'].includes(parts[0])) {
        return /^[a-zA-Z0-9_-]{11}$/.test(parts[1]) ? parts[1] : null;
      }
    }

    return null;
  }

  function getStreamLocalTime(timezone) {
    const now = new Date();
    const baseOpts = { hour: '2-digit', minute: '2-digit', hour12: false };
    let formatter;
    try {
      formatter = new Intl.DateTimeFormat('en-GB', { ...baseOpts, timeZone: timezone });
    } catch {
      formatter = new Intl.DateTimeFormat('en-GB', baseOpts);
    }

    const parts = formatter.formatToParts(now);
    const hourRaw = Number(parts.find((p) => p.type === 'hour')?.value ?? now.getHours());
    const minute = Number(parts.find((p) => p.type === 'minute')?.value ?? now.getMinutes());
    const hour = hourRaw % 24;
    return {
      hour,
      minute,
      totalMinutes: hour * 60 + minute,
      label: `${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`,
    };
  }

  function updateCloudTint() {
    const { totalMinutes, label } = getStreamLocalTime(config.streamTimezone);
    let tintClass = 'tint-night';
    let periodLabel = 'NIGHT';

    if (totalMinutes >= 390 && totalMinutes < 1050) {
      tintClass = 'tint-day';
      periodLabel = 'DAY';
    } else if ((totalMinutes >= 330 && totalMinutes < 390) || (totalMinutes >= 1050 && totalMinutes < 1140)) {
      tintClass = 'tint-dusk-dawn';
      periodLabel = 'DUSK/DAWN';
    }

    dom.cloudsOverlay.classList.remove('tint-day', 'tint-dusk-dawn', 'tint-night');
    dom.cloudsOverlay.classList.add(tintClass);
    cloudTintLabel = `${periodLabel} ${label}`;
    updateHud();
  }

  function syncCloudsVisibility() {
    const shouldShow = playbackState === 'OFFLINE' || config.testCloudsOverlay;
    dom.cloudsOverlay.classList.toggle('is-active', shouldShow);
  }

  function applyOverscale() {
    const factor = Math.max(100, Math.min(120, Number(config.overscalePercent) || 104)) / 100;
    document.documentElement.style.setProperty('--overscale-factor', factor.toFixed(2));
  }

  function applyAudioSettings() {
    if (!player) return;
    try {
      if (config.muted) {
        if (typeof player.mute === 'function') player.mute();
      } else {
        if (typeof player.unMute === 'function') player.unMute();
      }
      if (typeof player.setVolume === 'function') {
        player.setVolume(Math.max(0, Math.min(100, Number(config.volume) || 0)));
      }
    } catch {
      // Ignore transient YouTube API readiness races
    }
  }

  function setState(nextState) {
    if (playbackState !== nextState) {
      playbackState = nextState;
      syncCloudsVisibility();
    }
    updateHud();
  }

  function updateHud(latencySec = null) {
    if (!config.showDebugHud) return;
    dom.hudState.textContent = playbackState;
    dom.hudRecoveries.textContent = String(recoveries);
    dom.hudCloudTint.textContent = cloudTintLabel;

    if (latencySec === null || !Number.isFinite(latencySec)) {
      dom.hudLatency.textContent = playbackState === 'CACHED' ? 'CACHED' : '--';
    } else if (playbackState === 'CACHED') {
      dom.hudLatency.textContent = `${latencySec.toFixed(1)}s (CACHED)`;
    } else {
      dom.hudLatency.textContent = `${latencySec.toFixed(1)}s`;
    }
  }

  function isConnectionDegraded() {
    const conn = navigator.connection || navigator.mozConnection || navigator.webkitConnection;
    if (!conn) return false;
    if (conn.saveData) return true;
    if (typeof conn.downlink === 'number' && conn.downlink > 0 && conn.downlink < 1.5) return true;
    if (typeof conn.rtt === 'number' && conn.rtt > 600) return true;
    return conn.effectiveType === 'slow-2g' || conn.effectiveType === '2g';
  }

  async function checkConnectivity() {
    if (!navigator.onLine) return false;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 3500);
    try {
      await fetch(`https://www.youtube.com/generate_204?_=${Date.now()}`, {
        mode: 'no-cors',
        cache: 'no-store',
        signal: controller.signal,
      });
      return true;
    } catch {
      return false;
    } finally {
      clearTimeout(timeout);
    }
  }

  function activateCachePlayer() {
    if (!cachedBlobUrl) return false;
    if (dom.cachePlayer.src !== cachedBlobUrl) {
      dom.cachePlayer.src = cachedBlobUrl;
    }
    dom.cachePlayer.muted = true;
    dom.cachePlayer.loop = true;
    dom.cachePlayer.play().catch(() => {});
    dom.cachePlayer.classList.add('is-active');
    return true;
  }

  function deactivateCachePlayer() {
    dom.cachePlayer.classList.remove('is-active');
    try {
      dom.cachePlayer.pause();
    } catch {
      // Ignore pause errors if media element is empty
    }
  }

  async function prefetchStreamCache() {
    if (!daemonAvailable || !navigator.onLine) return;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 5000);
    try {
      const resp = await fetch(`${DAEMON_CACHE_URL}?_=${Date.now()}`, {
        cache: 'no-store',
        signal: controller.signal,
      });
      if (!resp.ok) return;
      const blob = await resp.blob();
      if (!blob || blob.size === 0) return;

      const nextUrl = URL.createObjectURL(blob);
      const prevUrl = cachedBlobUrl;
      cachedBlobUrl = nextUrl;

      if (!dom.cachePlayer.classList.contains('is-active')) {
        dom.cachePlayer.src = nextUrl;
      }
      if (prevUrl && prevUrl !== dom.cachePlayer.src) {
        URL.revokeObjectURL(prevUrl);
      }
    } catch {
      // Daemon cache endpoint unavailable; fall back to player DVR cushion
    } finally {
      clearTimeout(timeout);
    }
  }

  function startCachePrefetchLoop() {
    if (cachePrefetchTimer || !daemonAvailable) return;
    prefetchStreamCache();
    cachePrefetchTimer = setInterval(prefetchStreamCache, CACHE_PREFETCH_MS);
  }

  function resetLiveReference(currentTime = null) {
    const now = Date.now();
    let mediaSec = currentTime;
    if (mediaSec === null && player && typeof player.getCurrentTime === 'function') {
      try {
        mediaSec = Number(player.getCurrentTime()) || 0;
      } catch {
        mediaSec = 0;
      }
    }
    liveRefWallMs = now;
    liveRefMediaSec = Number.isFinite(mediaSec) && mediaSec > 0 ? mediaSec : 0;
    lastDriftSec = 0;
  }

  function computeTrueDriftSec(now, currentTime) {
    if (!liveRefWallMs || !liveRefMediaSec || currentTime <= 0) {
      resetLiveReference(currentTime);
      return 0;
    }
    const wallElapsedSec = Math.max(0, (now - liveRefWallMs) / 1000);
    const mediaElapsedSec = currentTime - liveRefMediaSec;
    if (mediaElapsedSec < -5) {
      resetLiveReference(currentTime);
      return 0;
    }
    const drift = wallElapsedSec - mediaElapsedSec;
    if (drift < -0.5) {
      resetLiveReference(currentTime);
      return 0;
    }
    return Math.max(0, drift);
  }

  function enterCachedFallback(reason) {
    if (playbackState === 'OFFLINE' || playbackState === 'CACHED') return;

    setState('CACHED');
    lastStallAt = Date.now();
    dom.curtain.classList.add('is-hidden');

    if (activateCachePlayer()) {
      return;
    }

    if (!player) return;
    try {
      if (typeof player.setPlaybackQuality === 'function') {
        player.setPlaybackQuality('medium');
      }
      const duration = typeof player.getDuration === 'function' ? player.getDuration() : 0;
      const current = typeof player.getCurrentTime === 'function' ? player.getCurrentTime() : 0;
      if (duration > config.slowBufferSec) {
        const target = Math.max(0, duration - config.slowBufferSec);
        if (Math.abs(current - target) > 4) {
          programmaticSeekUntil = Date.now() + SEEK_GRACE_MS;
          player.seekTo(target, true);
        }
      }
      if (typeof player.playVideo === 'function') {
        player.playVideo();
      }
    } catch {
      // Ignore transient seek/quality errors while buffering
    }
  }

  function exitCachedToLive() {
    deactivateCachePlayer();
    if (player) {
      try {
        if (typeof player.setPlaybackQuality === 'function') {
          player.setPlaybackQuality('default');
        }
        const duration = typeof player.getDuration === 'function' ? player.getDuration() : 0;
        if (duration > 0 && typeof player.seekTo === 'function') {
          programmaticSeekUntil = Date.now() + SEEK_GRACE_MS;
          lastSnapAt = Date.now();
          player.seekTo(duration, true);
        }
        if (typeof player.playVideo === 'function') {
          player.playVideo();
        }
      } catch {
        // Ignore transient seek errors
      }
    }
    resetLiveReference();
    recoveries += 1;
    setState('LIVE');
  }

  function snapToLiveEdge(manual = false) {
    if (!player || playbackState === 'OFFLINE') return;
    try {
      const duration = typeof player.getDuration === 'function' ? player.getDuration() : 0;
      if (duration > 0 && typeof player.seekTo === 'function') {
        programmaticSeekUntil = Date.now() + SEEK_GRACE_MS;
        lastSnapAt = Date.now();
        player.seekTo(duration, true);
      }
      if (typeof player.setPlaybackRate === 'function') {
        player.setPlaybackRate(1);
      }
      if (typeof player.playVideo === 'function') {
        player.playVideo();
      }
      resetLiveReference();
      if (manual) {
        deactivateCachePlayer();
        recoveries += 1;
        setState('LIVE');
      }
    } catch {
      // Ignore transient YouTube API errors
    }
  }

  function clearReconnectTimers() {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    if (offlineRecoveryTimer) {
      clearTimeout(offlineRecoveryTimer);
      offlineRecoveryTimer = null;
    }
  }

  function getBackoffDelayMs() {
    const exp = Math.min(reconnectAttempts, 4);
    return Math.min(30000, 2000 * (2 ** exp));
  }

  function enterOfflineMode() {
    deactivateCachePlayer();
    updateCloudTint();
    setState('OFFLINE');
    scheduleReconnect();
  }

  function scheduleReconnect() {
    if (reconnectTimer) return;
    const delay = getBackoffDelayMs();
    reconnectTimer = setTimeout(async () => {
      reconnectTimer = null;
      reconnectAttempts += 1;

      const online = await checkConnectivity();
      if (!online) {
        if (playbackState !== 'OFFLINE') {
          enterOfflineMode();
        } else {
          scheduleReconnect();
        }
        return;
      }

      if (!apiReady) {
        loadYouTubeApi();
        return;
      }

      if (!player) {
        initPlayer();
        return;
      }

      reloadActiveStream();
    }, delay);
  }

  function reloadActiveStream() {
    if (!currentVideoId) return;
    if (playbackState !== 'OFFLINE') {
      setState('RECOVERING');
    }
    dom.curtain.classList.remove('is-hidden');

    try {
      if (player && typeof player.loadVideoById === 'function') {
        player.loadVideoById({ videoId: currentVideoId });
        applyAudioSettings();
        return;
      }
    } catch {
      // Fall through to full player rebuild
    }

    initPlayer();
  }

  function recoverStream() {
    if (playbackState === 'OFFLINE') return;
    recoveries += 1;
    setState('RECOVERING');
    checkConnectivity().then((online) => {
      if (!online) {
        enterOfflineMode();
        return;
      }
      reloadActiveStream();
    });
  }

  function lockPlayerElement() {
    const iframe = typeof player?.getIframe === 'function' ? player.getIframe() : document.getElementById('yt-player');
    for (const el of [iframe, dom.cachePlayer]) {
      if (!el) continue;
      el.setAttribute('tabindex', '-1');
      el.setAttribute('aria-hidden', 'true');
      if (el.dataset && !el.dataset.inputLocked) {
        el.dataset.inputLocked = '1';
        el.addEventListener('focus', () => el.blur());
      }
    }
  }

  function onPlayerReady() {
    lockPlayerElement();
    applyAudioSettings();
    lastProgressAt = Date.now();
    if (typeof player.playVideo === 'function') {
      player.playVideo();
    }
  }

  function onPlayerStateChange(event) {
    const ytState = event.data;
    const YTState = window.YT?.PlayerState || {};

    if (ytState === YTState.PLAYING) {
      const now = Date.now();
      bufferingStartedAt = 0;
      consecutiveErrors = 0;
      lastProgressAt = now;
      dom.curtain.classList.add('is-hidden');

      if (playbackState === 'OFFLINE') {
        if (!offlineRecoveryTimer) {
          offlineRecoveryTimer = setTimeout(() => {
            offlineRecoveryTimer = null;
            if (!navigator.onLine) return;
            clearReconnectTimers();
            reconnectAttempts = 0;
            recoveries += 1;
            snapToLiveEdge(false);
            setState('LIVE');
          }, 1500);
        }
        return;
      }

      if (!liveRefWallMs || now <= programmaticSeekUntil) {
        resetLiveReference();
      }

      clearReconnectTimers();
      reconnectAttempts = 0;
      if (playbackState !== 'CACHED') {
        setState('LIVE');
      }
      return;
    }

    if (ytState === YTState.BUFFERING) {
      const now = Date.now();
      if (!bufferingStartedAt) {
        bufferingStartedAt = now;
      }
      lastStallAt = now;

      if (now > programmaticSeekUntil) {
        recentStallTimestamps = recentStallTimestamps.filter((ts) => now - ts <= STALL_WINDOW_MS);
        recentStallTimestamps.push(now);

        if (playbackState !== 'OFFLINE' && playbackState !== 'CACHED') {
          if (recentStallTimestamps.length >= 2 && navigator.onLine) {
            enterCachedFallback('repeated-stalls');
          } else {
            setState('BUFFERING');
          }
        }
      }
      return;
    }

    if (ytState === YTState.PAUSED) {
      if (playbackState !== 'OFFLINE' && navigator.onLine && player && typeof player.playVideo === 'function') {
        player.playVideo();
        if (playbackState === 'LIVE' && lastDriftSec > config.maxDriftSec) {
          snapToLiveEdge(false);
        }
      }
      return;
    }

    if (ytState === YTState.ENDED) {
      recoverStream();
    }
  }

  function onPlayerError() {
    consecutiveErrors += 1;
    checkConnectivity().then((online) => {
      if (!online || consecutiveErrors >= 2) {
        enterOfflineMode();
      } else {
        scheduleReconnect();
      }
    });
  }

  function initPlayer() {
    if (!apiReady || !window.YT?.Player || !currentVideoId) return;

    if (player && typeof player.destroy === 'function') {
      try {
        player.destroy();
      } catch {
        // Ignore teardown failures on stale iframes
      }
      player = null;
    }

    const playerVars = {
      autoplay: 1,
      controls: 0,
      disablekb: 1,
      fs: 0,
      iv_load_policy: 3,
      modestbranding: 1,
      playsinline: 1,
      rel: 0,
      mute: config.muted ? 1 : 0,
    };

    if (window.location.protocol.startsWith('http')) {
      playerVars.origin = window.location.origin;
    }

    player = new window.YT.Player('yt-player', {
      videoId: currentVideoId,
      playerVars,
      events: {
        onReady: onPlayerReady,
        onStateChange: onPlayerStateChange,
        onError: onPlayerError,
      },
    });
    lockPlayerElement();
  }

  function loadYouTubeApi() {
    if (window.YT?.Player) {
      apiReady = true;
      initPlayer();
      return;
    }
    if (apiLoading) return;

    apiLoading = true;
    const existing = document.getElementById('yt-iframe-api');
    if (existing) existing.remove();

    const script = document.createElement('script');
    script.id = 'yt-iframe-api';
    script.src = 'https://www.youtube.com/iframe_api';
    script.async = true;
    script.onerror = () => {
      apiLoading = false;
      enterOfflineMode();
      if (!apiRetryTimer) {
        apiRetryTimer = setTimeout(() => {
          apiRetryTimer = null;
          loadYouTubeApi();
        }, getBackoffDelayMs());
      }
    };
    document.head.appendChild(script);
  }

  window.onYouTubeIframeAPIReady = () => {
    apiLoading = false;
    apiReady = true;
    initPlayer();
  };

  function runWatchdogTick() {
    const now = Date.now();
    const tickDelta = now - lastTickAt;
    lastTickAt = now;

    if (tickDelta > SLEEP_GAP_MS) {
      updateCloudTint();
      if (playbackState === 'CACHED') {
        deactivateCachePlayer();
      }
      if (!navigator.onLine) {
        enterOfflineMode();
      } else {
        snapToLiveEdge(false);
        setState('LIVE');
      }
      return;
    }

    if (!player || typeof player.getPlayerState !== 'function') {
      updateHud(null);
      return;
    }

    let ytState = -1;
    let currentTime = 0;
    let duration = 0;
    try {
      ytState = player.getPlayerState();
      currentTime = Number(player.getCurrentTime()) || 0;
      duration = Number(player.getDuration()) || 0;
    } catch {
      updateHud(null);
      return;
    }

    const YTState = window.YT?.PlayerState || {};
    const trueDriftSec = ytState === YTState.PLAYING ? computeTrueDriftSec(now, currentTime) : lastDriftSec;
    lastDriftSec = trueDriftSec;

    if (Math.abs(currentTime - lastObservedTime) > 0.1) {
      lastObservedTime = currentTime;
      lastProgressAt = now;
    } else if (ytState === YTState.PLAYING && now - lastProgressAt > FREEZE_THRESHOLD_MS) {
      recoverStream();
      return;
    }

    if (playbackState === 'OFFLINE') {
      updateHud(trueDriftSec);
      return;
    }

    if (playbackState === 'CACHED') {
      if (bufferingStartedAt && now - bufferingStartedAt > OFFLINE_STALL_MS) {
        checkConnectivity().then((online) => {
          if (!online) enterOfflineMode();
        });
        updateHud(trueDriftSec);
        return;
      }

      const cachePlaying = !dom.cachePlayer.paused && dom.cachePlayer.classList.contains('is-active');
      if (
        (ytState === YTState.PLAYING || cachePlaying) &&
        now - lastStallAt >= STABLE_CUTBACK_MS &&
        navigator.onLine &&
        !isConnectionDegraded()
      ) {
        exitCachedToLive();
      }
      updateHud(trueDriftSec);
      return;
    }

    if (ytState === YTState.BUFFERING && bufferingStartedAt) {
      const stallMs = now - bufferingStartedAt;
      if (stallMs > OFFLINE_STALL_MS) {
        checkConnectivity().then((online) => {
          if (!online) {
            enterOfflineMode();
          } else {
            recoverStream();
          }
        });
      } else if (stallMs > SLOW_STALL_MS && now > programmaticSeekUntil && navigator.onLine) {
        enterCachedFallback('slow-buffering');
      }
    } else if (ytState === YTState.BUFFERING && now > programmaticSeekUntil && isConnectionDegraded()) {
      enterCachedFallback('slow-network-info');
    } else if (
      ytState === YTState.PLAYING &&
      trueDriftSec > config.maxDriftSec &&
      now - lastSnapAt >= SNAP_COOLDOWN_MS
    ) {
      recoveries += 1;
      snapToLiveEdge(false);
    }

    updateHud(trueDriftSec);
  }

  function handleStreamUrlChange(nextUrl) {
    config.streamUrl = nextUrl || DEFAULT_STREAM_URL;
    const nextId = extractVideoId(config.streamUrl);
    if (!nextId || nextId === currentVideoId) return;

    currentVideoId = nextId;
    deactivateCachePlayer();
    dom.curtain.classList.remove('is-hidden');
    if (playbackState === 'CACHED') {
      setState('LIVE');
    }

    if (apiReady && player && typeof player.loadVideoById === 'function') {
      try {
        player.loadVideoById({ videoId: currentVideoId });
        applyAudioSettings();
        return;
      } catch {
        // Fall back to initPlayer
      }
    }
    initPlayer();
  }

  window.livelyPropertyListener = (name, val) => {
    switch (name) {
      case 'streamUrl':
        handleStreamUrlChange(val);
        break;
      case 'streamTimezone':
        config.streamTimezone = typeof val === 'string' && val.trim() ? val.trim() : 'Asia/Tokyo';
        updateCloudTint();
        break;
      case 'maxDriftSec':
        config.maxDriftSec = Math.max(5, Number(val) || 12);
        break;
      case 'slowBufferSec':
        config.slowBufferSec = Math.max(10, Number(val) || 25);
        break;
      case 'overscalePercent':
        config.overscalePercent = Number(val) || 104;
        applyOverscale();
        break;
      case 'muted':
        config.muted = Boolean(val);
        applyAudioSettings();
        break;
      case 'volume':
        config.volume = Number(val) ?? 20;
        applyAudioSettings();
        break;
      case 'showAmbientThoughts':
        config.showAmbientThoughts = Boolean(val);
        window.TeleWindowOverlay?.setEnabled(config.showAmbientThoughts);
        break;
      case 'showDebugHud':
        config.showDebugHud = Boolean(val);
        dom.debugHud.classList.toggle('is-visible', config.showDebugHud);
        updateHud();
        break;
      case 'testCloudsOverlay':
        config.testCloudsOverlay = Boolean(val);
        updateCloudTint();
        syncCloudsVisibility();
        break;
      case 'snapToLive':
        snapToLiveEdge(true);
        break;
      default:
        break;
    }
  };

  window.addEventListener('offline', () => {
    enterOfflineMode();
  });

  window.addEventListener('online', () => {
    clearReconnectTimers();
    reconnectAttempts = 0;
    if (!apiReady) {
      loadYouTubeApi();
    } else if (playbackState === 'OFFLINE') {
      reloadActiveStream();
      scheduleReconnect();
    }
  });

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') {
      updateCloudTint();
      if (
        navigator.onLine &&
        playbackState !== 'OFFLINE' &&
        playbackState !== 'CACHED' &&
        lastDriftSec > config.maxDriftSec
      ) {
        snapToLiveEdge(false);
      }
    }
  });

  window.addEventListener('telewindow:daemon-connected', () => {
    daemonAvailable = true;
    startCachePrefetchLoop();
  });

  function installInputGuards() {
    const blockedEvents = [
      'mousemove',
      'mouseenter',
      'mouseleave',
      'mouseover',
      'mouseout',
      'mousedown',
      'mouseup',
      'click',
      'dblclick',
      'contextmenu',
      'wheel',
      'pointermove',
      'pointerenter',
      'pointerleave',
      'pointerover',
      'pointerout',
      'pointerdown',
      'pointerup',
      'keydown',
      'keyup',
      'keypress',
      'dragstart',
      'selectstart',
    ];
    const swallow = (event) => {
      event.stopPropagation();
      event.stopImmediatePropagation();
      if (event.cancelable) {
        event.preventDefault();
      }
      if (document.activeElement && typeof document.activeElement.blur === 'function') {
        document.activeElement.blur();
      }
    };
    for (const target of [window, dom.inputShield].filter(Boolean)) {
      for (const eventName of blockedEvents) {
        target.addEventListener(eventName, swallow, { capture: true, passive: false });
      }
    }
  }

  function bootstrap() {
    installInputGuards();
    parseQueryOverrides();
    currentVideoId = extractVideoId(config.streamUrl) || extractVideoId(DEFAULT_STREAM_URL);
    applyOverscale();
    dom.debugHud.classList.toggle('is-visible', config.showDebugHud);
    updateCloudTint();
    syncCloudsVisibility();

    setInterval(updateCloudTint, TINT_INTERVAL_MS);
    setInterval(runWatchdogTick, WATCHDOG_INTERVAL_MS);
    startCachePrefetchLoop();

    if (!navigator.onLine) {
      enterOfflineMode();
    } else {
      loadYouTubeApi();
    }
  }

  bootstrap();
})();
