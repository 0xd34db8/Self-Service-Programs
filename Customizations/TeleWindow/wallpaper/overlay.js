(() => {
  'use strict';

  const WS_URL = 'ws://127.0.0.1:8765/ws/wallpaper';
  const RECONNECT_INTERVAL_MS = 10000;
  const TOAST_DURATION_MS = 14000;

  const dom = {
    toast: document.getElementById('ambient-toast'),
    text: document.getElementById('ambient-toast-text'),
    provider: document.getElementById('ambient-toast-provider'),
    time: document.getElementById('ambient-toast-time'),
  };

  let enabled = true;
  let socket = null;
  let reconnectTimer = null;
  let hideTimer = null;

  function formatToastTime(timestamp) {
    if (!timestamp) return '';
    const date = new Date(timestamp);
    if (Number.isNaN(date.getTime())) return String(timestamp);
    return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }

  function hideToast() {
    if (hideTimer) {
      clearTimeout(hideTimer);
      hideTimer = null;
    }
    dom.toast.classList.remove('is-visible');
    dom.toast.setAttribute('aria-hidden', 'true');
  }

  function showToast({ thought, provider = '', timestamp = '' }) {
    if (!enabled || !thought) return;

    dom.text.textContent = String(thought);
    dom.provider.textContent = provider ? String(provider).toUpperCase() : '';
    dom.time.textContent = formatToastTime(timestamp);

    dom.toast.classList.add('is-visible');
    dom.toast.setAttribute('aria-hidden', 'false');

    if (hideTimer) clearTimeout(hideTimer);
    hideTimer = setTimeout(hideToast, TOAST_DURATION_MS);
  }

  function scheduleReconnect() {
    if (!enabled || reconnectTimer) return;
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      connect();
    }, RECONNECT_INTERVAL_MS);
  }

  function disconnect() {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    if (socket) {
      try {
        socket.onopen = null;
        socket.onmessage = null;
        socket.onerror = null;
        socket.onclose = null;
        socket.close();
      } catch {
        // Ignore close errors on closed sockets
      }
      socket = null;
    }
  }

  function connect() {
    if (!enabled) return;
    if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) {
      return;
    }

    try {
      socket = new WebSocket(WS_URL);
    } catch {
      socket = null;
      scheduleReconnect();
      return;
    }

    socket.onopen = () => {
      window.dispatchEvent(new CustomEvent('telewindow:daemon-connected'));
    };

    socket.onmessage = (event) => {
      let payload;
      try {
        payload = JSON.parse(event.data);
      } catch {
        return;
      }

      if (payload?.type === 'ambient_thought' && payload.thought) {
        showToast(payload);
      }
    };

    socket.onerror = () => {
      // Quietly fall back to offline standalone mode without noisy console errors
    };

    socket.onclose = () => {
      socket = null;
      scheduleReconnect();
    };
  }

  function setEnabled(nextEnabled) {
    enabled = Boolean(nextEnabled);
    if (!enabled) {
      hideToast();
      disconnect();
    } else {
      connect();
    }
  }

  window.TeleWindowOverlay = {
    setEnabled,
    showToast,
    hideToast,
  };

  if (enabled) {
    connect();
  }
})();
