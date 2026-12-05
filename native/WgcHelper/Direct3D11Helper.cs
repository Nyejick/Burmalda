// Adapted from Microsoft's WPF Windows.Graphics.Capture sample helper:
// https://github.com/microsoft/Windows.UI.Composition-Win32-Samples
// Copyright (c) Microsoft Corporation. All rights reserved. Licensed under MIT.

using System.Runtime.InteropServices;
using Windows.Graphics.DirectX.Direct3D11;
using SharpDX.Direct3D;

namespace ScreenObservation.WgcHelper;

internal sealed class Direct3D11Helper : IDisposable
{
    [DllImport("d3d11.dll", EntryPoint = "CreateDirect3D11DeviceFromDXGIDevice",
        ExactSpelling = true, CallingConvention = CallingConvention.StdCall)]
    private static extern int CreateDirect3D11DeviceFromDXGIDevice(nint dxgiDevice, out nint graphicsDevice);

    private SharpDX.Direct3D11.Device? _nativeDevice;

    private Direct3D11Helper(SharpDX.Direct3D11.Device nativeDevice, IDirect3DDevice winRtDevice)
    {
        _nativeDevice = nativeDevice;
        WinRtDevice = winRtDevice;
    }

    public IDirect3DDevice WinRtDevice { get; }

    public static Direct3D11Helper Create()
    {
        var nativeDevice = new SharpDX.Direct3D11.Device(
            DriverType.Hardware,
            SharpDX.Direct3D11.DeviceCreationFlags.BgraSupport);
        try
        {
            using var dxgiDevice = nativeDevice.QueryInterface<SharpDX.DXGI.Device>();
            var hr = CreateDirect3D11DeviceFromDXGIDevice(dxgiDevice.NativePointer, out var unknown);
            Marshal.ThrowExceptionForHR(hr);
            try
            {
                var winRtDevice = Marshal.GetObjectForIUnknown(unknown) as IDirect3DDevice
                    ?? throw new InvalidOperationException("Could not wrap the Direct3D 11 device as a WinRT device.");
                return new Direct3D11Helper(nativeDevice, winRtDevice);
            }
            finally
            {
                Marshal.Release(unknown);
            }
        }
        catch
        {
            nativeDevice.Dispose();
            throw;
        }
    }

    public void Dispose()
    {
        _nativeDevice?.Dispose();
        _nativeDevice = null;
        if (Marshal.IsComObject(WinRtDevice))
        {
            Marshal.ReleaseComObject(WinRtDevice);
        }
    }
}
