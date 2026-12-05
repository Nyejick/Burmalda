# Building the WGC helper on Windows

## Requirements

- Windows 10 version 1903 (build 18362) or later.
- The .NET 8 SDK. The built framework-dependent application also requires the .NET 8 Desktop Runtime on the machine where it runs.
- An x64 Windows environment. The project targets `net8.0-windows10.0.18362.0` and `x64`.

## Local build

From the repository root, run in PowerShell:

```powershell
.\native\WgcHelper\build.ps1 -Configuration Release
```

Use `Debug` instead of `Release` when needed. The script checks that it is running on Windows with the .NET 8 SDK, restores the project's NuGet dependencies, builds with deterministic/CI compiler settings, and checks that the expected executable and runtime metadata were produced. NuGet package versions are specified in `WgcHelper.csproj`.

The full output directory is:

```text
native/WgcHelper/bin/Release/net8.0-windows10.0.18362.0/
```

Keep the complete directory together when copying or packaging the helper. It contains `WgcHelper.exe`, the managed assembly, dependency/runtime configuration files, and required package assemblies. The local MCP server can discover the standard Release or Debug build output automatically. For another location, set `SCREEN_OBSERVATION_WGC_HELPER` to the full path of `WgcHelper.exe` before starting the server.

## Installing the helper with the Python package

After a Release build, run this from the repository root in PowerShell:

```powershell
.\native\WgcHelper\package-wheel.ps1 -Configuration Release
```

The script stages the complete .NET output under `screenshot_mcp_server/_native/WgcHelper`, builds a Python wheel, verifies that the wheel contains the executable, runtime metadata and SharpDX assemblies, then removes the temporary staging directory. When the package is installed on Windows, the local server checks this package-local helper path automatically. The environment-variable override still takes precedence.

The produced wheel has a `py3-none-win_amd64` compatibility tag, so installers only select it on Windows x64; it is not a universal wheel. The installed helper also requires the .NET 8 Desktop Runtime. The matching `dotnet-output` directory is provided for manual installation; if using that directory instead of the wheel, point `SCREEN_OBSERVATION_WGC_HELPER` at its `WgcHelper.exe`.

## Windows CI

`.github/workflows/wgc-helper-windows.yml` runs on `windows-latest` for pushes and pull requests that touch the helper, its package discovery, or its workflow, and can also be started manually. It restores and builds the project through the PowerShell script, then uploads the `wgc-helper-win-x64` artifact for 14 days. The artifact contains both `wheel/*.whl` (a Python package with the helper embedded for automatic discovery after installation) and `dotnet-output/` (the full framework-dependent output for manual placement).

The CI job is a Windows compile/package check. It does not interact with the Windows Graphics Capture picker or verify a real capture device. Those behaviors still need a manual smoke test on a supported Windows PC: launch the helper, choose a window or display in the system picker, request a frame through the local server, then pause and stop the session.
