````mermaid
flowchart TB
    subgraph External["External Services ($0 Free Tiers)"]
        YT["YouTube Live Stream<br/>(eg: TBS NEWS DIG Shinjuku(https://www.youtube.com/watch?v=u7kCTaCX_J4))"]
        P1["1. Google AI Studio (Free)<br/>gemini-3.8-flash"]
        P2["2. Groq (Free)<br/>llama-4-scout-17b-16e-instruct"]
        P3["3. OpenRouter (Free)<br/>openrouter/free (Vision Router)"]
    end

    subgraph LocalGPU["Local GPU Fallback (6 GB VRAM)"]
        P4["4. Ollama (127.0.0.1:11434)<br/>qwen3-vl:4b (num_ctx=4096, keep_alive=2m)"]
    end

    subgraph Desktop["Windows Desktop — Lively Wallpaper (WebView2 / WorkerW)"]
        LP["LivelyInfo.json &<br/>LivelyProperties.json"]
        UI["wallpaper/index.html<br/>(Live Video + Ambient Toast Overlay)"]
        WD["Playback Watchdog<br/>(Live-Edge Drift & Stall Recovery)"]
        YTPlayer["YouTube IFrame Player<br/>(Overscaled, Hardware Decoded)"]

        LP -->|"livelyPropertyListener()"| UI
        UI <--> WD
        WD -->|"seekTo / reload"| YTPlayer
    end

    subgraph CompanionUI["Interactive Chat Surface"]
        Hotkey["Global Hotkey / Tray Popover<br/>(Ctrl+Shift+Space)<br/>Lightweight Frameless Window"]
    end

    subgraph Daemon["Local Companion Daemon — Python (127.0.0.1:8765)"]
        API["FastAPI + WebSocket Hub<br/>(/ws/wallpaper, /ws/chat, /api/*)"]
        StreamMgr["Stream Resolver & Frame Grabber<br/>(yt-dlp HLS cache + ffmpeg snapshot)"]
        DiffGate["Visual Change Gate<br/>(Downscaled Luma/MAD + Region Mask)"]
        Scheduler["Ambient Observation Scheduler<br/>(Interval + Quiet Hours + Cooldown)"]
        Brain["Companion Brain<br/>(Prompt Builder + JSON Repair + Memory)"]
        Router["Vision Fallback Router<br/>(Ordered Chain + Circuit Breaker)"]
        Store["SQLite State<br/>(Chat History + Scene Observations)"]

        API <--> Brain
        Scheduler --> StreamMgr
        StreamMgr --> DiffGate
        DiffGate -->|"Delta > Threshold"| Brain
        API -->|"On-Demand Chat"| StreamMgr
        Brain <--> Store
        Brain <--> Router
    end

    YT -->|"Adaptive Live Video"| YTPlayer
    YT -->|"Cached HLS (.m3u8) Single Frame"| StreamMgr
    Router -->|"Primary"| P1
    Router -.->|"429 / 503 / Timeout"| P2
    Router -.->|"429 / 503 / Timeout"| P3
    Router -.->|"Offline / All Cloud Exhausted"| P4
    API <-->|"WebSocket: ambient_thought / status"| UI
    API <-->|"WebSocket: user_msg / assistant_reply"| Hotkey```
````
