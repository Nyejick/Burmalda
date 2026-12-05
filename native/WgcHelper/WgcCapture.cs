using System.Net;
using System.Net.Http;
using System.Net.Http.Headers;
using System.IO;
using System.Text;
using System.Text.Json;
using Windows.Graphics;
using Windows.Graphics.Capture;
using Windows.Graphics.DirectX;
using Windows.Graphics.Imaging;
using Windows.Storage.Streams;

namespace ScreenObservation.WgcHelper;

internal sealed class WgcCapture : IDisposable
{
    private const int MaxSide = 7680;
    private const long MaxPixels = 16_777_216;
    private const int MaxJpegBytes = 8 * 1024 * 1024;
    private const int FramePoolBufferCount = 1;
    private static readonly HttpClient Http = new() { Timeout = TimeSpan.FromSeconds(10) };

    private readonly object _gate = new();
    private readonly object _resourceGate = new();
    private readonly Direct3D11Helper _device;
    private readonly string _gatewayUrl;
    private readonly string _token;
    private readonly Action<string> _report;
    private bool _deviceReleased;
    private Direct3D11CaptureFramePool? _framePool;
    private GraphicsCaptureSession? _session;
    private SizeInt32 _lastSize;
    private string? _pendingRequestId;
    private CancellationTokenSource? _requestCancellation;
    private bool _oneShotClaimed;
    private bool _uploadInFlight;
    private bool _disposed;

    public WgcCapture(GraphicsCaptureItem item, string gatewayUrl, string token, Action<string> report)
    {
        _gatewayUrl = gatewayUrl.TrimEnd('/');
        _token = token;
        _report = report;
        if (!IsSupportedSize(item.Size))
        {
            throw new InvalidOperationException(
                "Размер выбранного источника вне допустимого диапазона: каждая сторона до 7680 пикселей, всего до 16,777,216 пикселей.");
        }
        _device = Direct3D11Helper.Create();
        try
        {
            var initialSize = item.Size;
            if (!IsSupportedSize(initialSize))
            {
                throw new InvalidOperationException(
                    "Размер выбранного источника вне допустимого диапазона: каждая сторона до 7680 пикселей, всего до 16,777,216 пикселей.");
            }
            _lastSize = initialSize;
            _framePool = Direct3D11CaptureFramePool.CreateFreeThreaded(
                _device.WinRtDevice,
                DirectXPixelFormat.B8G8R8A8UIntNormalized,
                FramePoolBufferCount,
                initialSize);
            _framePool.FrameArrived += OnFrameArrived;
            _session = _framePool.CreateCaptureSession(item);
        }
        catch
        {
            _framePool?.Dispose();
            _device.Dispose();
            throw;
        }
    }

    public async Task SetPendingRequestAsync(string requestId)
    {
        Exception? startError = null;
        CancellationToken cancellationToken = default;
        lock (_resourceGate)
        {
            GraphicsCaptureSession? initialSession;
            lock (_gate)
            {
                if (_disposed || _oneShotClaimed || _pendingRequestId is not null || string.IsNullOrWhiteSpace(requestId))
                {
                    return;
                }
                _pendingRequestId = requestId;
                _requestCancellation = new CancellationTokenSource();
                cancellationToken = _requestCancellation.Token;
                initialSession = _session;
            }

            if (initialSession is null)
            {
                lock (_gate) _oneShotClaimed = true;
                startError = new ObjectDisposedException(nameof(WgcCapture));
            }
        }

        if (startError is not null)
        {
            await FailAndDisposeIfCurrentAsync(requestId, "capture_failed", startError.Message, cancellationToken);
            return;
        }

        bool claimed;
        try
        {
            claimed = await TryClaimPendingRequestAsync(requestId, cancellationToken);
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            return;
        }
        catch (Exception ex)
        {
            await FailAndDisposeIfCurrentAsync(requestId, "capture_failed", ex.Message, cancellationToken);
            return;
        }

        if (!claimed)
        {
            await FailAndDisposeIfCurrentAsync(
                requestId,
                "capture_failed",
                "Сервер отклонил claim однокадрового запроса.",
                cancellationToken);
            return;
        }

        lock (_resourceGate)
        {
            GraphicsCaptureSession? session;
            lock (_gate)
            {
                if (_disposed || cancellationToken.IsCancellationRequested ||
                    !string.Equals(_pendingRequestId, requestId, StringComparison.Ordinal)) return;
                session = _session;
            }

            if (session is null)
            {
                lock (_gate)
                {
                    if (!_oneShotClaimed)
                    {
                        _oneShotClaimed = true;
                        startError = new ObjectDisposedException(nameof(WgcCapture));
                    }
                }
            }
            else
            {
                try
                {
                    session.StartCapture();
                }
                catch (Exception ex)
                {
                    lock (_gate)
                    {
                        if (!_oneShotClaimed)
                        {
                            _oneShotClaimed = true;
                            startError = ex;
                        }
                    }
                }
            }
        }

        if (startError is not null)
        {
            await FailAndDisposeIfCurrentAsync(requestId, "capture_failed", startError.Message, cancellationToken);
        }
    }

    public void CancelPendingRequest()
    {
        string? requestId;
        lock (_gate)
        {
            if (_disposed || _uploadInFlight) return;
            requestId = _pendingRequestId;
        }
        if (requestId is not null) DisposeIfCurrentRequest(requestId);
    }

    private async void OnFrameArrived(Direct3D11CaptureFramePool sender, object args)
    {
        Direct3D11CaptureFrame? frame = null;
        SoftwareBitmap? bitmap = null;
        string? requestId = null;
        byte[]? jpegData = null;
        CancellationTokenSource? requestCancellation = null;
        CancellationToken cancellationToken = default;
        var failureCode = "capture_failed";
        var uploadAccepted = false;
        try
        {
            lock (_gate)
            {
                if (_disposed || _oneShotClaimed || _pendingRequestId is null) return;
                requestId = _pendingRequestId;
                _oneShotClaimed = true;
                requestCancellation = _requestCancellation;
                if (requestCancellation is not null) cancellationToken = requestCancellation.Token;
            }

            var exactRequestId = requestId ?? throw new InvalidOperationException("Однокадровый запрос не был захвачен.");
            if (requestCancellation is null) throw new InvalidOperationException("Токен однокадрового запроса отсутствует.");

            if (!await TryAuthorizeReadAsync(exactRequestId, cancellationToken))
            {
                StopCaptureResources();
                await FailAndDisposeIfCurrentAsync(
                    exactRequestId,
                    "capture_failed",
                    "Сервер отклонил authorize-read однокадрового запроса.",
                    cancellationToken);
                return;
            }

            lock (_gate)
            {
                if (_disposed || cancellationToken.IsCancellationRequested ||
                    !string.Equals(_pendingRequestId, exactRequestId, StringComparison.Ordinal)) return;
                frame = sender.TryGetNextFrame();
            }
            if (frame is null) throw new InvalidOperationException("WGC не предоставил кадр для единственного запроса.");

            var size = frame.ContentSize;
            if (!IsSupportedSize(size))
            {
                throw new InvalidOperationException("Размер выбранного источника вне допустимого диапазона: каждая сторона до 7680 пикселей, всего до 16,777,216 пикселей.");
            }
            if (size.Width != _lastSize.Width || size.Height != _lastSize.Height)
            {
                throw new InvalidOperationException("Размер выбранного источника изменился до получения кадра; однокадровый захват остановлен.");
            }

            bitmap = await SoftwareBitmap.CreateCopyFromSurfaceAsync(frame.Surface);
            frame.Dispose();
            frame = null;
            StopCaptureResources();

            cancellationToken.ThrowIfCancellationRequested();
            failureCode = "encode_failed";
            jpegData = await EncodeJpegAsync(bitmap);
            cancellationToken.ThrowIfCancellationRequested();
            lock (_gate)
            {
                if (_disposed || !string.Equals(_pendingRequestId, exactRequestId, StringComparison.Ordinal)) return;
            }
            if (jpegData.Length > MaxJpegBytes)
            {
                throw new InvalidOperationException("JPEG-кадр больше лимита 8 MiB и не был отправлен.");
            }

            using var request = new HttpRequestMessage(
                HttpMethod.Post,
                $"{_gatewayUrl}/api/native/frames/{Uri.EscapeDataString(exactRequestId)}");
            request.Headers.Add("X-Capture-Token", _token);
            request.Content = new ByteArrayContent(jpegData);
            request.Content.Headers.ContentType = new MediaTypeHeaderValue("image/jpeg");

            Task<HttpResponseMessage> sendTask;
            failureCode = "upload_failed";
            lock (_gate)
            {
                if (_disposed || cancellationToken.IsCancellationRequested ||
                    !string.Equals(_pendingRequestId, exactRequestId, StringComparison.Ordinal)) return;
                _uploadInFlight = true;
                try
                {
                    sendTask = Http.SendAsync(request, cancellationToken);
                }
                catch
                {
                    _uploadInFlight = false;
                    throw;
                }
            }

            HttpResponseMessage response;
            try
            {
                response = await sendTask;
            }
            catch
            {
                lock (_gate)
                {
                    if (string.Equals(_pendingRequestId, exactRequestId, StringComparison.Ordinal))
                    {
                        _uploadInFlight = false;
                    }
                }
                throw;
            }

            using (response)
            {
                if (response.StatusCode != HttpStatusCode.OK)
                {
                    lock (_gate)
                    {
                        if (string.Equals(_pendingRequestId, exactRequestId, StringComparison.Ordinal))
                        {
                            _uploadInFlight = false;
                        }
                    }
                    throw new HttpRequestException($"Локальный сервер отклонил кадр (HTTP {(int)response.StatusCode}).");
                }

                if (!ClearCurrentRequest(exactRequestId)) return;
            }

            uploadAccepted = true;
            _report($"Один кадр {size.Width}×{size.Height} передан локальному MCP-серверу.");
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            // Stop, manager expiry, or pause cancels locally without reporting a frame failure.
        }
        catch (ObjectDisposedException) when (cancellationToken.IsCancellationRequested)
        {
            // Local cancellation may dispose WGC resources while this callback drains.
        }
        catch (Exception ex)
        {
            if (requestId is not null && !uploadAccepted)
            {
                await FailAndDisposeIfCurrentAsync(requestId, failureCode, ex.Message, cancellationToken);
            }
            else if (!uploadAccepted)
            {
                Dispose();
                _report($"Ошибка WGC-кадра: {ex.Message}");
            }
        }
        finally
        {
            frame?.Dispose();
            bitmap?.Dispose();
            if (jpegData is not null) Array.Clear(jpegData, 0, jpegData.Length);
            if (requestCancellation is not null)
            {
                var disposeCancellation = false;
                lock (_gate)
                {
                    if (ReferenceEquals(_requestCancellation, requestCancellation))
                    {
                        _requestCancellation = null;
                        disposeCancellation = true;
                    }
                }
                if (disposeCancellation) requestCancellation.Dispose();
            }
        }
    }

    private async Task<bool> TryClaimPendingRequestAsync(string requestId, CancellationToken cancellationToken)
    {
        using var request = new HttpRequestMessage(
            HttpMethod.Post,
            $"{_gatewayUrl}/api/native/pending-frame/{Uri.EscapeDataString(requestId)}/claim");
        request.Headers.Add("X-Capture-Token", _token);
        using var response = await Http.SendAsync(request, cancellationToken);
        if (response.StatusCode == HttpStatusCode.Conflict) return false;
        if (response.StatusCode != HttpStatusCode.OK)
        {
            throw new HttpRequestException($"Локальный сервер отклонил claim (HTTP {(int)response.StatusCode}).");
        }

        using var document = JsonDocument.Parse(await response.Content.ReadAsStringAsync());
        var root = document.RootElement;
        if (root.TryGetProperty("claimed", out var claimed) && claimed.ValueKind == JsonValueKind.True &&
            root.TryGetProperty("request_id", out var claimedId) && claimedId.ValueKind == JsonValueKind.String &&
            string.Equals(claimedId.GetString(), requestId, StringComparison.Ordinal))
        {
            return true;
        }
        throw new InvalidDataException("Ответ claim не подтвердил тот же request_id.");
    }

    private async Task<bool> TryAuthorizeReadAsync(string requestId, CancellationToken cancellationToken)
    {
        using var request = new HttpRequestMessage(
            HttpMethod.Post,
            $"{_gatewayUrl}/api/native/pending-frame/{Uri.EscapeDataString(requestId)}/authorize-read");
        request.Headers.Add("X-Capture-Token", _token);
        using var response = await Http.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, cancellationToken);
        if (response.StatusCode == HttpStatusCode.Conflict) return false;
        if (response.StatusCode != HttpStatusCode.OK)
        {
            throw new HttpRequestException($"Локальный сервер отклонил authorize-read (HTTP {(int)response.StatusCode}).");
        }
        return true;
    }

    private async Task PostFailureAsync(string requestId, string failureCode, CancellationToken cancellationToken)
    {
        if (failureCode is not ("capture_failed" or "encode_failed" or "upload_failed"))
        {
            throw new ArgumentOutOfRangeException(nameof(failureCode));
        }

        using var request = new HttpRequestMessage(
            HttpMethod.Post,
            $"{_gatewayUrl}/api/native/pending-frame/{Uri.EscapeDataString(requestId)}/fail")
        {
            Content = new StringContent(JsonSerializer.Serialize(new { code = failureCode }), Encoding.UTF8, "application/json"),
        };
        request.Headers.Add("X-Capture-Token", _token);
        using var response = await Http.SendAsync(request, cancellationToken);
        if (!response.IsSuccessStatusCode)
        {
            throw new HttpRequestException($"Локальный сервер не принял failure code (HTTP {(int)response.StatusCode}).");
        }
    }

    private async Task FailAndDisposeIfCurrentAsync(
        string requestId,
        string failureCode,
        string detail,
        CancellationToken cancellationToken)
    {
        if (cancellationToken.IsCancellationRequested || !IsCurrentRequest(requestId)) return;
        try
        {
            await PostFailureAsync(requestId, failureCode, cancellationToken);
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            return;
        }
        catch (Exception ex) when (cancellationToken.IsCancellationRequested)
        {
            return;
        }
        catch (Exception ex)
        {
            _report($"Не удалось передать код ошибки {failureCode}: {ex.Message}");
        }
        finally
        {
            if (ClearCurrentRequest(requestId)) Dispose();
        }
        _report($"Однокадровый WGC-запрос завершён с кодом {failureCode}: {detail}");
    }

    private bool IsCurrentRequest(string requestId)
    {
        lock (_gate)
        {
            return !_disposed && string.Equals(_pendingRequestId, requestId, StringComparison.Ordinal);
        }
    }

    private bool ClearCurrentRequest(string requestId)
    {
        lock (_gate)
        {
            if (!string.Equals(_pendingRequestId, requestId, StringComparison.Ordinal)) return false;
            _pendingRequestId = null;
            _uploadInFlight = false;
            return true;
        }
    }

    private void DisposeIfCurrentRequest(string requestId)
    {
        lock (_resourceGate)
        {
            lock (_gate)
            {
                if (_disposed || _uploadInFlight ||
                    !string.Equals(_pendingRequestId, requestId, StringComparison.Ordinal)) return;
                _pendingRequestId = null;
                _oneShotClaimed = true;
            }
            Dispose();
        }
    }

    private static bool IsSupportedSize(SizeInt32 size) =>
        size.Width > 0 && size.Height > 0 &&
        size.Width <= MaxSide && size.Height <= MaxSide &&
        (long)size.Width * size.Height <= MaxPixels;

    private static async Task<byte[]> EncodeJpegAsync(SoftwareBitmap bitmap)
    {
        using var stream = new InMemoryRandomAccessStream();
        var encoder = await BitmapEncoder.CreateAsync(BitmapEncoder.JpegEncoderId, stream);
        encoder.SetSoftwareBitmap(bitmap);
        await encoder.FlushAsync();
        if (stream.Size < 1 || stream.Size > MaxJpegBytes)
        {
            throw new InvalidOperationException("Encoded JPEG is empty or exceeds the 8 MiB limit.");
        }

        stream.Seek(0);
        using var reader = new DataReader(stream.GetInputStreamAt(0));
        await reader.LoadAsync((uint)stream.Size);
        var bytes = new byte[checked((int)reader.UnconsumedBufferLength)];
        reader.ReadBytes(bytes);
        return bytes;
    }

    private void StopCaptureResources()
    {
        lock (_resourceGate)
        {
            (GraphicsCaptureSession? session, Direct3D11CaptureFramePool? framePool) resources;
            lock (_gate)
            {
                resources = TakeCaptureResourcesLocked();
            }
            try
            {
                DisposeCaptureResources(resources.session, resources.framePool);
            }
            finally
            {
                DisposeDeviceOnce();
            }
        }
    }

    private (GraphicsCaptureSession? session, Direct3D11CaptureFramePool? framePool) TakeCaptureResourcesLocked()
    {
        var session = _session;
        _session = null;
        var framePool = _framePool;
        _framePool = null;
        return (session, framePool);
    }

    private void DisposeCaptureResources(GraphicsCaptureSession? session, Direct3D11CaptureFramePool? framePool)
    {
        Exception? cleanupError = null;
        if (framePool is not null)
        {
            try { framePool.FrameArrived -= OnFrameArrived; }
            catch (Exception ex) { cleanupError = ex; }
        }
        try { session?.Dispose(); }
        catch (Exception ex) { cleanupError ??= ex; }
        try { framePool?.Dispose(); }
        catch (Exception ex) { cleanupError ??= ex; }
        if (cleanupError is not null) throw cleanupError;
    }

    private void DisposeDeviceOnce()
    {
        if (_deviceReleased) return;
        _deviceReleased = true;
        _device.Dispose();
    }

    public void Dispose()
    {
        lock (_resourceGate)
        {
            CancellationTokenSource? requestCancellation;
            (GraphicsCaptureSession? session, Direct3D11CaptureFramePool? framePool) resources;
            lock (_gate)
            {
                if (_disposed) return;
                _disposed = true;
                _pendingRequestId = null;
                _uploadInFlight = false;
                requestCancellation = _requestCancellation;
                _requestCancellation = null;
                resources = TakeCaptureResourcesLocked();
            }
            try
            {
                requestCancellation?.Cancel();
            }
            finally
            {
                try
                {
                    DisposeCaptureResources(resources.session, resources.framePool);
                }
                finally
                {
                    try
                    {
                        DisposeDeviceOnce();
                    }
                    finally
                    {
                        requestCancellation?.Dispose();
                    }
                }
            }
        }
    }
}
