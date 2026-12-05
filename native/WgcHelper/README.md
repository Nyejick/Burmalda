# Windows Graphics Capture helper

This is an optional Windows desktop companion for the local screen-observation MCP server. It uses the Windows system `GraphicsCapturePicker`; it does not enumerate or select a source silently. The browser-based capture page remains available as a fallback.

## Build

Requirements: Windows 10 version 1903/build 18362 or later, the .NET 8 Desktop Runtime, and the .NET 8 SDK. WGC support is also checked at runtime and may be unavailable on a particular device.

From the repository root in PowerShell:

```powershell
dotnet build .\native\WgcHelper\WgcHelper.csproj -c Release
```

The local server auto-discovers `native\WgcHelper\bin\Release\net8.0-windows10.0.18362.0\WgcHelper.exe` (or the matching Debug output). For a different build or installed location, set `SCREEN_OBSERVATION_WGC_HELPER` to the full path of `WgcHelper.exe` before starting the MCP server. Keep the companion executable and its `.dll`/`.json` runtime files together.

After starting an observation session through MCP, open the local capture page and click **Выбрать источник в Windows**. The helper opens its visible window; click **Выбрать окно или экран**, then choose a window/display in the Windows system picker. The helper remains visible and provides local pause/stop controls. Resume after a pause requires a new picker selection. The page's **Выбрать через браузер** button remains an alternative.

## Frame and lifecycle contract

The WGC frame pool is drained to release native buffers, but a frame is copied to a CPU bitmap, JPEG-encoded, and sent to the loopback gateway only while one MCP frame request is pending. The server accepts that frame only once and validates/re-encodes it in memory. No continuous video stream, OCR, model analysis, input control, or disk recording is implemented.

The server passes a random per-session token to the helper in its child-process environment. The helper presents it in an HTTP header to the local WGC-only consent/frame/lifecycle routes. Pause/stop clears server-side frame state immediately; the helper polls lifecycle state every 250 ms and disposes the WGC session when it observes pause/stop. Disposal cancels an in-flight HTTP upload; its temporary JPEG byte buffer is cleared when the callback unwinds. Closing the helper while active ends the native session. The browser page does not own or stop a WGC session merely because its tab is closed.

## Verification status

The Python gateway protocol and lifecycle are covered by integration tests. This project was not built or run on Windows in the Linux Sandbox, so the .NET package restore, picker behavior, device support, and native WGC frame extraction still require a Windows build-and-smoke-test before production use.

## Microsoft references

- [Screen capture for Windows apps](https://learn.microsoft.com/en-us/windows/apps/develop/media-authoring-processing/screen-capture) documents the system `GraphicsCapturePicker`, desktop-window initialization, frame-pool/session setup, frame-arrival handling, and disposing each acquired frame.
- [Call Windows Runtime APIs in desktop apps](https://learn.microsoft.com/en-us/windows/apps/desktop/modernize/winrt-apis-desktop-apps) documents the Windows-version-specific TFM approach for .NET 6 and later. This project targets `net8.0-windows10.0.18362.0` rather than using the legacy Windows SDK Contracts package approach.
- Microsoft's [WPF screen-capture sample](https://github.com/microsoft/Windows.UI.Composition-Win32-Samples/tree/master/dotnet/WPF/ScreenCapture) demonstrates WGC in a desktop app. The adapted D3D11-to-WinRT helper is based on its [Direct3D11Helper.cs](https://github.com/microsoft/Windows.UI.Composition-Win32-Samples/blob/master/dotnet/WPF/ScreenCapture/Composition.WindowsRuntimeHelpers/Direct3D11Helper.cs), under the sample's MIT license; the frame-pool pattern is shown in [BasicCapture.cs](https://github.com/microsoft/Windows.UI.Composition-Win32-Samples/blob/master/dotnet/WPF/ScreenCapture/CaptureSampleCore/BasicCapture.cs).
