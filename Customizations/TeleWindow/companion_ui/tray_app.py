"""Windows system tray icon, Ctrl+Shift+Space global hotkey, and frameless chat popover."""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

import httpx
import keyboard
from PIL import Image, ImageDraw
import pystray
import uvicorn
import webview

from daemon.config import Settings, get_settings

logger = logging.getLogger("telewindow.tray")


def create_tray_icon(size: int = 64) -> Image.Image:
    """Render a crisp TW monogram tray icon matching logo.svg."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad_x = max(2, round(size * 0.06))
    pad_y = max(6, round(size * 0.16))
    radius = max(3, round(size * 0.1))
    draw.rounded_rectangle(
        [pad_x, pad_y, size - pad_x - 1, size - pad_y - 1],
        radius=radius,
        fill=(255, 255, 255, 255),
        outline=(16, 18, 24, 255),
        width=max(1, size // 32),
    )

    stroke = max(2, round(size * 0.065))
    top_y = round(size * 0.34)
    bot_y = round(size * 0.66)

    # Draw 'T' on left half
    t_left = round(size * 0.18)
    t_right = round(size * 0.44)
    t_mid = (t_left + t_right) // 2
    draw.line([(t_left, top_y), (t_right, top_y)], fill=(0, 0, 0, 255), width=stroke)
    draw.line([(t_mid, top_y), (t_mid, bot_y)], fill=(0, 0, 0, 255), width=stroke)

    # Draw 'W' on right half
    w_x0 = round(size * 0.48)
    w_x1 = round(size * 0.56)
    w_x2 = round(size * 0.65)
    w_x3 = round(size * 0.74)
    w_x4 = round(size * 0.82)
    draw.line(
        [
            (w_x0, top_y),
            (w_x1, bot_y),
            (w_x2, round(size * 0.43)),
            (w_x3, bot_y),
            (w_x4, top_y),
        ],
        fill=(0, 0, 0, 255),
        width=stroke,
        joint="curve",
    )
    return img


def compute_popover_geometry(
    screen_width: int,
    screen_height: int,
    *,
    width: int = 420,
    height: int = 580,
    margin_x: int = 16,
    margin_bottom: int = 64,
) -> tuple[int, int, int, int]:
    """Compute bottom-right popover (x, y, width, height) above the Windows taskbar."""
    win_w = min(width, max(320, screen_width - (margin_x * 2)))
    win_h = min(height, max(380, screen_height - margin_bottom - 24))
    x = max(0, screen_width - win_w - margin_x)
    y = max(0, screen_height - win_h - margin_bottom)
    return x, y, win_w, win_h


class CompanionClient:
    """Thin synchronous HTTP client used by tray actions to control the local daemon."""

    def __init__(self, base_url: str, http_client: httpx.Client | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(timeout=15.0)

    def is_healthy(self) -> bool:
        try:
            resp = self._client.get(f"{self.base_url}/api/health", timeout=1.5)
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    def check_window_now(self) -> dict[str, Any]:
        resp = self._client.post(f"{self.base_url}/api/observe/now", timeout=20.0)
        resp.raise_for_status()
        return resp.json()

    def mute_ambient(self, minutes: int = 60) -> dict[str, Any]:
        resp = self._client.post(f"{self.base_url}/api/mute", json={"minutes": minutes}, timeout=5.0)
        resp.raise_for_status()
        return resp.json()

    def get_provider_status_summary(self) -> str:
        resp = self._client.get(f"{self.base_url}/api/health", timeout=3.0)
        resp.raise_for_status()
        data = resp.json()
        providers = data.get("providers") or {}
        chain = data.get("fallback_chain") or list(providers.keys())
        parts = [f"{name}: {providers[name]['status']}" for name in chain if name in providers]
        return " | ".join(parts) if parts else "No providers configured"

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


class WindowBridge:
    """JS-accessible API exposed inside the frameless pywebview chat popover."""

    def __init__(self, on_hide: Any) -> None:
        self._on_hide = on_hide

    def hide_window(self) -> None:
        self._on_hide()


class TeleWindowTrayApp:
    """Manages the embedded FastAPI daemon, Windows tray icon, hotkey, and chat popover."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.base_url = f"http://{self.settings.daemon_host}:{self.settings.daemon_port}"
        self.client = CompanionClient(self.base_url)

        self._server: uvicorn.Server | None = None
        self._server_thread: threading.Thread | None = None
        self._tray_icon: pystray.Icon | None = None
        self._window: webview.Window | None = None
        self._visible = False
        self._quitting = False
        self._hotkey_registered = False

    def ensure_daemon_running(self, timeout_s: float = 12.0) -> None:
        """Start uvicorn in-process if the local companion daemon is not already running."""
        if self.client.is_healthy():
            return

        config = uvicorn.Config(
            "daemon.main:app",
            host=self.settings.daemon_host,
            port=self.settings.daemon_port,
            log_level="warning",
        )
        self._server = uvicorn.Server(config)
        self._server_thread = threading.Thread(target=self._server.run, daemon=True, name="telewindow-daemon")
        self._server_thread.start()

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.client.is_healthy():
                return
            time.sleep(0.15)

        logger.warning("Companion daemon did not answer /api/health within %.1fs", timeout_s)

    def _get_screen_size(self) -> tuple[int, int]:
        try:
            screens = webview.screens
            if screens:
                return int(screens[0].width), int(screens[0].height)
        except Exception:
            pass
        return 1920, 1080

    def _focus_popover_input(self) -> None:
        if self._window is None:
            return
        try:
            self._window.evaluate_js("window.focusChatInput && window.focusChatInput();")
        except Exception:
            pass

        if os.name == "nt":
            try:
                import ctypes

                hwnd = ctypes.windll.user32.FindWindowW(None, "TeleWindow Companion")
                if hwnd:
                    ctypes.windll.user32.ShowWindow(hwnd, 5)
                    ctypes.windll.user32.SetForegroundWindow(hwnd)
            except Exception:
                pass

    def show_chat(self) -> None:
        if self._window is None:
            return
        screen_w, screen_h = self._get_screen_size()
        x, y, _, _ = compute_popover_geometry(screen_w, screen_h)
        try:
            self._window.move(x, y)
            self._window.show()
            self._visible = True
            threading.Timer(0.08, self._focus_popover_input).start()
        except Exception as exc:
            logger.debug("Failed to show chat popover: %s", exc)

    def hide_chat(self) -> None:
        if self._window is None:
            return
        try:
            self._window.hide()
        except Exception:
            pass
        self._visible = False

    def toggle_chat(self) -> None:
        if self._visible:
            self.hide_chat()
        else:
            self.show_chat()

    def _notify(self, title: str, message: str) -> None:
        if self._tray_icon is not None:
            try:
                self._tray_icon.notify(message, title)
            except Exception:
                pass

    def _run_background(self, fn: Any) -> None:
        threading.Thread(target=fn, daemon=True).start()

    def _on_check_now(self) -> None:
        try:
            result = self.client.check_window_now()
            if result.get("should_speak") and result.get("thought"):
                self._notify("TeleWindow Observation", str(result["thought"]))
            else:
                self._notify("TeleWindow", "Checked live window (no notable change).")
        except Exception as exc:
            self._notify("TeleWindow Error", f"Check failed: {exc}")

    def _on_mute_hour(self) -> None:
        try:
            self.client.mute_ambient(60)
            self._notify("TeleWindow", "Ambient observations muted for 1 hour.")
        except Exception as exc:
            self._notify("TeleWindow Error", f"Mute failed: {exc}")

    def _on_provider_status(self) -> None:
        try:
            summary = self.client.get_provider_status_summary()
            self._notify("Provider Status", summary)
        except Exception as exc:
            self._notify("TeleWindow Error", f"Status check failed: {exc}")

    def _on_window_closing(self) -> bool:
        if self._quitting:
            return True
        self.hide_chat()
        return False

    def _register_hotkey(self) -> None:
        try:
            keyboard.add_hotkey("ctrl+shift+space", self.toggle_chat)
            self._hotkey_registered = True
        except Exception as exc:
            logger.warning("Could not register Ctrl+Shift+Space hotkey: %s", exc)

    def _start_tray(self) -> None:
        menu = pystray.Menu(
            pystray.MenuItem("Open Chat", lambda _icon, _item: self.toggle_chat(), default=True),
            pystray.MenuItem("Check Window Now", lambda _icon, _item: self._run_background(self._on_check_now)),
            pystray.MenuItem("Mute Ambient Thoughts (1h)", lambda _icon, _item: self._run_background(self._on_mute_hour)),
            pystray.MenuItem("Provider Status", lambda _icon, _item: self._run_background(self._on_provider_status)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", lambda _icon, _item: self.quit()),
        )
        self._tray_icon = pystray.Icon(
            "TeleWindow",
            create_tray_icon(64),
            "TeleWindow Companion (Ctrl+Shift+Space)",
            menu=menu,
        )
        threading.Thread(target=self._tray_icon.run, daemon=True, name="telewindow-tray").start()

    def quit(self) -> None:
        """Shut down hotkeys, tray icon, webview window, and embedded daemon."""
        if self._quitting:
            return
        self._quitting = True

        if self._hotkey_registered:
            try:
                keyboard.unhook_all_hotkeys()
            except Exception:
                pass
            self._hotkey_registered = False

        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass

        if self._window is not None:
            try:
                self._window.destroy()
            except Exception:
                pass

        if self._server is not None:
            self._server.should_exit = True

        self.client.close()

    def run(self) -> None:
        """Boot daemon if needed, create hidden popover, register hotkey/tray, and enter GUI loop."""
        self.ensure_daemon_running()

        screen_w, screen_h = self._get_screen_size()
        x, y, win_w, win_h = compute_popover_geometry(screen_w, screen_h)
        bridge = WindowBridge(on_hide=self.hide_chat)

        self._window = webview.create_window(
            title="TeleWindow Companion",
            url=f"{self.base_url}/chat",
            x=x,
            y=y,
            width=win_w,
            height=win_h,
            frameless=True,
            on_top=True,
            hidden=True,
            resizable=True,
            background_color="#090b0f",
            js_api=bridge,
        )
        self._window.events.closing += self._on_window_closing

        self._register_hotkey()
        self._start_tray()
        webview.start()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    app = TeleWindowTrayApp()
    app.run()


if __name__ == "__main__":
    main()
