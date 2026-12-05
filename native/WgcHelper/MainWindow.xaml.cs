using System.ComponentModel;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Windows;
using System.Windows.Interop;
using Windows.Graphics.Capture;
using WinRT.Interop;

namespace ScreenObservation.WgcHelper;

public partial class MainWindow : Window
{
    private static readonly HttpClient Http = new() { Timeout = TimeSpan.FromSeconds(2) };
    private readonly string _gatewayUrl;
    private readonly string _token;
    private readonly string _sessionId;
    private WgcCapture? _capture;
    private bool _pollStarted;
    private bool _remoteShutdown;
    private bool _allowClose;
    private bool _closePending;
    private bool _canChoose = true;
    private bool _pickerOpen;
    private int _consecutivePollErrors;

    public MainWindow()
    {
        InitializeComponent();
        _gatewayUrl = (Environment.GetEnvironmentVariable("SCREEN_OBSERVATION_GATEWAY_URL") ?? "").TrimEnd('/');
        _token = Environment.GetEnvironmentVariable("SCREEN_OBSERVATION_CAPTURE_TOKEN") ?? "";
        _sessionId = Environment.GetEnvironmentVariable("SCREEN_OBSERVATION_SESSION_ID") ?? "";
        if (string.IsNullOrWhiteSpace(_gatewayUrl) || string.IsNullOrWhiteSpace(_token) || string.IsNullOrWhiteSpace(_sessionId))
        {
            PickButton.IsEnabled = false;
            PauseButton.IsEnabled = false;
            StopButton.IsEnabled = false;
            StatusText.Text = "Не переданы параметры локального шлюза. Закройте это окно и запустите WGC через локальную панель.";
        }
        if (!GraphicsCaptureSession.IsSupported())
        {
            PickButton.IsEnabled = false;
            StatusText.Text = "Windows Graphics Capture не поддерживается на этом устройстве или в этой версии Windows. Используйте браузерный fallback.";
        }
    }

    private void Window_Loaded(object sender, RoutedEventArgs e)
    {
        if (!_pollStarted && !string.IsNullOrWhiteSpace(_gatewayUrl) && !string.IsNullOrWhiteSpace(_token))
        {
            _pollStarted = true;
            _ = PollGatewayAsync();
        }
    }

    private async void PickButton_Click(object sender, RoutedEventArgs e)
    {
        PickButton.IsEnabled = false;
        _pickerOpen = true;
        WgcCapture? candidate = null;
        var authorized = false;
        try
        {
            var picker = new GraphicsCapturePicker();
            var hwnd = new WindowInteropHelper(this).Handle;
            InitializeWithWindow.Initialize(picker, hwnd);
            var item = await picker.PickSingleItemAsync();
            if (_remoteShutdown || _allowClose) return;
            if (item is null)
            {
                StatusText.Text = "Выбор отменён. Захват остался выключенным; можно попробовать снова или выбрать браузерный fallback.";
                return;
            }

            StatusText.Text = $"Выбран источник: {item.DisplayName}. Подтверждаем локальную сессию…";
            candidate = new WgcCapture(item, _gatewayUrl, _token, ReportStatus);
            await PostNativeAsync("/api/native/consent");
            authorized = true;
            if (_remoteShutdown || _allowClose) return;
            _capture = candidate;
            candidate = null;
            PauseButton.IsEnabled = true;
            StatusText.Text = "Источник выбран и подтверждён. Ожидается запрос get_current_frame; WGC пока не запущен.";
        }
        catch (Exception ex)
        {
            candidate?.Dispose();
            if (authorized)
            {
                try { await PostNativeAsync("/api/native/client-ended"); } catch { }
            }
            StatusText.Text = $"Не удалось начать WGC: {ex.Message}. Можно использовать браузерный fallback.";
        }
        finally
        {
            candidate?.Dispose();
            _pickerOpen = false;
            if (!_remoteShutdown && _capture is null)
            {
                PickButton.IsEnabled = _canChoose;
                PauseButton.IsEnabled = false;
            }
        }
    }

    private async void PauseButton_Click(object sender, RoutedEventArgs e)
    {
        PauseButton.IsEnabled = false;
        try
        {
            await PostNativeAsync("/api/native/pause");
            DisposeCapture();
            StatusText.Text = "Наблюдение на паузе; WGC остановлен и кадр удалён. Для возобновления вызовите resume_observation, затем выберите источник снова.";
            PickButton.IsEnabled = false;
        }
        catch (Exception ex)
        {
            StatusText.Text = $"Не удалось подтвердить паузу на локальном сервере: {ex.Message}. Проверяем состояние сессии; WGC останется активен, пока сервер не подтвердит паузу или остановку.";
            PauseButton.IsEnabled = _capture is not null;
        }
    }

    private async void StopButton_Click(object sender, RoutedEventArgs e)
    {
        StopButton.IsEnabled = false;
        _remoteShutdown = true;
        DisposeCapture();
        try { await PostNativeAsync("/api/native/stop"); }
        catch
        {
            try { await PostNativeAsync("/api/native/client-ended"); } catch { }
        }
        _remoteShutdown = true;
        _allowClose = true;
        Close();
    }

    private async Task PollGatewayAsync()
    {
        while (!_remoteShutdown && !_allowClose)
        {
            try
            {
                using var response = await Http.GetAsync($"{_gatewayUrl}/api/state");
                response.EnsureSuccessStatusCode();
                using var document = JsonDocument.Parse(await response.Content.ReadAsStringAsync());
                var root = document.RootElement;
                var status = root.TryGetProperty("status", out var statusValue) ? statusValue.GetString() : "idle";
                var backend = root.TryGetProperty("capture_backend", out var backendValue) ? backendValue.GetString() : null;
                var sessionId = root.TryGetProperty("session_id", out var sessionValue) ? sessionValue.GetString() : null;
                _consecutivePollErrors = 0;

                if (!string.Equals(sessionId, _sessionId, StringComparison.Ordinal))
                {
                    _remoteShutdown = true;
                    DisposeCapture();
                    Dispatcher.BeginInvoke(new Action(Close));
                    return;
                }

                if (status is "stopped" or "idle")
                {
                    _remoteShutdown = true;
                    DisposeCapture();
                    Dispatcher.BeginInvoke(new Action(Close));
                    return;
                }
                if (status == "active" && backend != "wgc")
                {
                    // Another explicitly chosen client won the consent race. Revoke this helper token only.
                    try { await PostNativeAsync("/api/native/client-ended"); } catch { }
                    _remoteShutdown = true;
                    DisposeCapture();
                    Dispatcher.BeginInvoke(new Action(Close));
                    return;
                }
                if (status == "paused")
                {
                    Dispatcher.Invoke(() =>
                    {
                        DisposeCapture();
                        _canChoose = false;
                        PickButton.IsEnabled = false;
                        StatusText.Text = "Наблюдение на паузе. Возобновите сессию через MCP и выберите источник снова.";
                    });
                }
                else if (status == "awaiting_consent")
                {
                    Dispatcher.Invoke(() =>
                    {
                        DisposeCapture();
                        _canChoose = true;
                        PickButton.IsEnabled = !_pickerOpen;
                        StatusText.Text = "Ожидается выбор окна или экрана в системном picker Windows.";
                    });
                }
                else if (status == "active" && backend == "wgc")
                {
                    _canChoose = false;
                    var capture = _capture;
                    if (capture is not null)
                    {
                        using var pendingResponse = await GetNativeAsync("/api/native/pending-frame");
                        if (pendingResponse.IsSuccessStatusCode)
                        {
                            using var pendingDocument = JsonDocument.Parse(await pendingResponse.Content.ReadAsStringAsync());
                            var requestId = pendingDocument.RootElement.TryGetProperty("request_id", out var requestValue) &&
                                requestValue.ValueKind == JsonValueKind.String
                                    ? requestValue.GetString()
                                    : null;
                            if (!string.IsNullOrWhiteSpace(requestId))
                            {
                                await capture.SetPendingRequestAsync(requestId);
                            }
                            else
                            {
                                capture.CancelPendingRequest();
                            }
                        }
                    }
                }
            }
            catch (Exception ex)
            {
                _consecutivePollErrors++;
                if (_consecutivePollErrors >= 5)
                {
                    Dispatcher.Invoke(() =>
                    {
                        DisposeCapture();
                        StatusText.Text = $"Связь с локальным шлюзом потеряна ({ex.Message}); WGC остановлен.";
                    });
                    _remoteShutdown = true;
                    Dispatcher.BeginInvoke(new Action(Close));
                    return;
                }
            }

            await Task.Delay(250);
        }
    }

    private async Task<HttpResponseMessage> GetNativeAsync(string path)
    {
        using var request = new HttpRequestMessage(HttpMethod.Get, _gatewayUrl + path);
        request.Headers.Add("X-Capture-Token", _token);
        return await Http.SendAsync(request);
    }

    private async Task PostNativeAsync(string path)
    {
        using var request = new HttpRequestMessage(HttpMethod.Post, _gatewayUrl + path)
        {
            Content = new StringContent("{}", Encoding.UTF8, "application/json"),
        };
        request.Headers.Add("X-Capture-Token", _token);
        using var response = await Http.SendAsync(request);
        if (!response.IsSuccessStatusCode)
        {
            var detail = await response.Content.ReadAsStringAsync();
            throw new InvalidOperationException($"HTTP {(int)response.StatusCode}: {detail}");
        }
    }

    private void ReportStatus(string text)
    {
        if (!Dispatcher.HasShutdownStarted)
        {
            Dispatcher.BeginInvoke(() => StatusText.Text = text);
        }
    }

    private void DisposeCapture()
    {
        _capture?.Dispose();
        _capture = null;
        PauseButton.IsEnabled = false;
    }

    protected override void OnClosing(CancelEventArgs e)
    {
        if (!_allowClose)
        {
            e.Cancel = true;
            if (!_closePending)
            {
                _closePending = true;
                _ = NotifyAndCloseAsync();
            }
            return;
        }

        DisposeCapture();
        base.OnClosing(e);
    }

    private async Task NotifyAndCloseAsync()
    {
        var shouldNotify = !_remoteShutdown;
        _remoteShutdown = true;
        DisposeCapture();
        if (shouldNotify)
        {
            try { await PostNativeAsync("/api/native/client-ended"); } catch { }
        }
        _allowClose = true;
        Dispatcher.BeginInvoke(new Action(Close));
    }
}
