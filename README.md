# Screen Observation MCP — local capture MVP

A consent-gated prototype for requesting one fresh screen frame through MCP. It offers an optional native Windows Graphics Capture (WGC) companion and retains the explicit browser picker as a fallback. Both paths require a user-selected source and hand frames to MCP only on demand.

## What it does

- Starts with screen capture **off**.
- Exposes MCP tools to start, inspect, pause, resume and stop an observation session.
- Serves a local page at `http://127.0.0.1:8765`. If the Windows helper is built, the user can start it and approve a source in the Windows system picker; otherwise or by choice, the browser picker remains available.
- In WGC mode, drains native frames but copies/encodes/uploads one JPEG only while `get_current_frame` is pending. Browser mode keeps its selected stream in the browser and also uploads only a requested JPEG.
- Offers an optional crop from the most recently requested frame.
- Binds the capture gateway to loopback only, does not write frames to disk, clears the in-memory frame on pause/stop, and exposes no mouse/keyboard control.

The frame returned by MCP is image content. Whether a particular MCP host forwards that image to its vision model is host-specific and must be tested separately.

## Run from source

Python 3.10–3.12 is supported by this prototype.

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS/Linux:
source .venv/bin/activate
python -m pip install -e .
screenshot_mcp_server-server
```

Configure the command `screenshot_mcp_server-server` as a **local stdio MCP server** in an MCP host that runs on the same Windows computer. The process also starts a local-only capture page on port 8765. If that port is occupied, use `screenshot_mcp_server-server --gateway-port 8766` and open `http://127.0.0.1:8766`.

### Optional native WGC helper

On Windows 10 version 1903/build 18362 or later, install the .NET 8 Desktop Runtime and SDK, then build the helper from the repository root:

```powershell
dotnet build .\native\WgcHelper\WgcHelper.csproj -c Release
```

The server auto-discovers the resulting `WgcHelper.exe` under the helper's Release/Debug build output. To use a different location, set `SCREEN_OBSERVATION_WGC_HELPER` to its full path before starting the MCP server. The helper checks `GraphicsCaptureSession.IsSupported()` at runtime. See [`native/WgcHelper/README.md`](native/WgcHelper/README.md) for details and the current Windows test boundary.

## User flow

1. Call `start_observation` from the MCP host. This creates a waiting session but does not start screen capture.
2. On the same computer, open the returned `capture_page` URL.
3. If available, click **Выбрать источник в Windows** and then choose a window/display in the native Windows picker. Or click **Выбрать через браузер** to use the browser's system picker.
4. Call `get_current_frame` when one still image is needed. Only that requested JPEG is posted to the loopback gateway.
5. Call `pause_observation` or `stop_observation` when done. Pause/stop clear the in-memory frame; the native helper polls lifecycle state about every 250 ms and releases WGC after it sees the change. This interval is not a hard upper bound: gateway response time and communication errors can add delay. The browser page is woken by the local long-poll event and then stops its track. Resume requires the user to select and approve a source again.

The local **Stop** button ends browser capture immediately, before waiting for the server response. An MCP-initiated pause/stop closes the server-side frame gate immediately; a bounded long-poll event wakes the page, which then rereads authoritative state from `/api/state` and stops its browser stream. The event contains only a monotonically increasing revision—never a frame, token, or source label—and at most 32 event requests may wait at once. A browser page reload ends its stream and the client reports that the session ended. Closing the MCP process also stops the local gateway. The native WGC helper keeps its existing lifecycle and polling behavior.

### Optional local OCR adapter

`screenshot_mcp_server.local_ocr.LocalOcrAnalyzer` implements the existing
`FrameAnalyzer` contract and returns word-level text observations with source-
frame bounding boxes. Its default backend runs the Tesseract command locally,
passes frame bytes through stdin, and does not call an external OCR service.
The adapter is not wired into capture or MCP tools; it can analyze a
`FrameAnalysisRequest` independently of the capture lifecycle.

Tesseract is an optional system dependency, not a Python package dependency.
For Debian/Ubuntu, install the engine and the language data you need, for
example:

```bash
sudo apt install tesseract-ocr tesseract-ocr-eng tesseract-ocr-rus
```

On Windows, install Tesseract with the desired language data and make
`tesseract.exe` available on `PATH`, or pass its path to `TesseractBackend`.
Use `language="eng"`, `language="rus"`, or `language="eng+rus"` as needed.
If the executable or language data is missing, analysis returns a `FAILED`
result and capture can continue without OCR. Confidence scores are backend-
reported hints, not calibrated probabilities. Results are unverified and can
miss or misread text.

## MCP tools

| Tool | Purpose |
|---|---|
| `start_observation` | Create a waiting session and return the local capture page URL; does not capture yet. |
| `get_observation_status` | Report session state and latest frame metadata (not image content). |
| `pause_observation` | Pause the selected capture path and clear the frame; requires explicit source selection to resume. |
| `resume_observation` | Return to awaiting consent; does not restart capture. |
| `stop_observation` | Stop the session and clear its frame. |
| `get_current_frame` | Request exactly one fresh image from the approved source. |
| `request_region_crop` | Return a bounded crop from the latest in-memory frame. |

## Safety and prototype boundaries

This remains a local proof of concept, not a production security boundary or a confirmed Cue integration. The optional WGC companion is implemented in source but was not built or exercised on Windows in the Linux Sandbox; restore/build, picker behavior and frame extraction remain a Windows smoke-test gate. The MCP process must run on the same PC as the capture helper/page; a remote/cloud MCP host cannot use `127.0.0.1` on the user's Windows PC.

The gateway binds only to `127.0.0.1`. The `/api/events` long-poll endpoint adds a local event surface but is served by that same loopback-only gateway; it returns only a revision, caps waiting requests at 32, and has no unbounded subscriber queue. Browser-facing mutation routes require same-origin checks; native-helper routes instead require the session token. The event endpoint also rejects cross-site requests using Origin and/or Fetch Metadata. These controls reduce accidental exposure but are not a substitute for a reviewed authentication design. Do not expose or tunnel the gateway, including `/api/events`, or bind it to a public/network interface. Screen contents are sensitive and untrusted input. Frames are not persisted by this prototype, but an MCP host or downstream model may process or retain returned image content under its own policies.

Protected/system surfaces may be blank or unavailable. No bypass is attempted. No VLM backend is bundled, and the prototype does not claim accurate object counts or automatic screen interpretation. The optional OCR adapter recognizes text only when a local engine and its language data are installed.

## Development checks

```bash
python -m unittest discover -s tests -v
python -m unittest discover -s perception_eval/tests -v
```

Run both commands to cover the project and evaluation-harness Python tests. The state-machine and gateway tests use synthetic in-memory images. They do not validate Windows picker behavior, WGC device support, native frame extraction, or Cue-host image handling.
