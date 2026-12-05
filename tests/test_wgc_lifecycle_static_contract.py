from __future__ import annotations

from pathlib import Path
import unittest


_REPO = Path(__file__).resolve().parents[1]
_WGC = _REPO / "native" / "WgcHelper"


class WgcLifecycleStaticContractTests(unittest.TestCase):
    def test_wgc_starts_only_after_pending_claim_and_callback_authorization(self) -> None:
        source = (_WGC / "WgcCapture.cs").read_text(encoding="utf-8")
        main_window = (_WGC / "MainWindow.xaml.cs").read_text(encoding="utf-8")
        constructor = source[
            source.index("public WgcCapture(") :
            source.index("public async Task SetPendingRequestAsync(")
        ]
        pending_method = source[
            source.index("public async Task SetPendingRequestAsync(") :
            source.index("public void CancelPendingRequest()")
        ]
        callback = source[
            source.index("private async void OnFrameArrived") :
            source.index("private async Task<bool> TryClaimPendingRequestAsync")
        ]

        consent = main_window.index('await PostNativeAsync("/api/native/consent");')
        pending_poll = main_window.index('GetNativeAsync("/api/native/pending-frame")')
        set_pending = main_window.index("await capture.SetPendingRequestAsync(requestId)")

        self.assertNotIn("StartCapture", constructor)
        self.assertLess(pending_method.index("_pendingRequestId = requestId;"), pending_method.index("session.StartCapture();"))
        self.assertLess(consent, pending_poll)
        self.assertLess(pending_poll, set_pending)

        claim = pending_method.index("await TryClaimPendingRequestAsync(requestId, cancellationToken)")
        start_capture = pending_method.index("session.StartCapture();")
        claim_rejection = pending_method.index("if (!claimed)", claim)
        claim_rejection_fail = pending_method.index("await FailAndDisposeIfCurrentAsync(", claim_rejection)
        claim_rejection_return = pending_method.index("return;", claim_rejection_fail)
        claim_exception = pending_method.index("catch (Exception ex)", claim)
        claim_exception_fail = pending_method.index("await FailAndDisposeIfCurrentAsync(", claim_exception)
        claim_exception_return = pending_method.index("return;", claim_exception_fail)
        claim_cancel = pending_method.index("catch (OperationCanceledException)", claim)
        claim_cancel_return = pending_method.index("return;", claim_cancel)
        self.assertLess(pending_method.index("_pendingRequestId = requestId;"), claim)
        self.assertLess(claim, start_capture)
        self.assertLess(claim_rejection_return, start_capture)
        self.assertLess(claim_exception_return, start_capture)
        self.assertLess(claim_cancel_return, start_capture)

        latch = callback.index("_oneShotClaimed = true;")
        authorize_read = callback.index("await TryAuthorizeReadAsync(exactRequestId, cancellationToken)")
        frame_read = callback.index("sender.TryGetNextFrame()")
        self.assertLess(latch, authorize_read)
        self.assertLess(authorize_read, frame_read)
        self.assertEqual(callback.count("await TryAuthorizeReadAsync(exactRequestId, cancellationToken)"), 1)
        self.assertNotIn("TryClaimPendingRequestAsync", callback)
        authorize_rejection = callback.index("if (!await TryAuthorizeReadAsync")
        rejection_dispose = callback.index("StopCaptureResources();", authorize_rejection)
        rejection_fail = callback.index("await FailAndDisposeIfCurrentAsync(", authorize_rejection)
        rejection_return = callback.index("return;", rejection_fail)
        self.assertLess(rejection_dispose, rejection_fail)
        self.assertLess(rejection_fail, rejection_return)
        self.assertLess(rejection_return, frame_read)
        success_lock = callback.index("lock (_gate)", rejection_return)
        self.assertNotIn("await", callback[success_lock:frame_read])
        self.assertEqual(callback.count("sender.TryGetNextFrame()"), 1)

    def test_first_frame_is_copied_then_resources_disposed_before_single_upload(self) -> None:
        source = (_WGC / "WgcCapture.cs").read_text(encoding="utf-8")
        callback = source[
            source.index("private async void OnFrameArrived") :
            source.index("private async Task<bool> TryClaimPendingRequestAsync")
        ]
        stop_resources = source[
            source.index("private void StopCaptureResources()") :
            source.index("private (GraphicsCaptureSession?")
        ]
        dispose_resources = source[
            source.index("private void DisposeCaptureResources(") :
            source.index("private void DisposeDeviceOnce()")
        ]
        dispose_device = source[
            source.index("private void DisposeDeviceOnce()") :
            source.index("public void Dispose()")
        ]

        copy_surface = callback.index("SoftwareBitmap.CreateCopyFromSurfaceAsync(frame.Surface)")
        frame_dispose = callback.index("frame.Dispose();", copy_surface)
        stop_capture = callback.index("StopCaptureResources();", copy_surface)
        encode = callback.index("EncodeJpegAsync(bitmap)")
        upload = callback.index("Http.SendAsync(request, cancellationToken)")
        finally_cleanup = callback[callback.index("finally\n        {") :]

        self.assertLess(copy_surface, stop_capture)
        self.assertLess(copy_surface, frame_dispose)
        self.assertLess(frame_dispose, stop_capture)
        self.assertLess(stop_capture, encode)
        self.assertLess(encode, upload)
        self.assertEqual(callback.count("Http.SendAsync(request, cancellationToken)"), 1)
        self.assertIn("DisposeCaptureResources(resources.session, resources.framePool);", stop_resources)
        self.assertIn("DisposeDeviceOnce();", stop_resources)
        self.assertIn("session?.Dispose();", dispose_resources)
        self.assertIn("framePool?.Dispose();", dispose_resources)
        self.assertIn("_device.Dispose();", dispose_device)
        self.assertIn("bitmap?.Dispose();", finally_cleanup)
        self.assertIn("if (jpegData is not null) Array.Clear(jpegData, 0, jpegData.Length);", callback)

    def test_exact_claim_and_allowlisted_fail_routes_are_used(self) -> None:
        source = (_WGC / "WgcCapture.cs").read_text(encoding="utf-8")
        claim_method = source[
            source.index("private async Task<bool> TryClaimPendingRequestAsync") :
            source.index("private async Task<bool> TryAuthorizeReadAsync")
        ]
        authorize_method = source[
            source.index("private async Task<bool> TryAuthorizeReadAsync") :
            source.index("private async Task PostFailureAsync")
        ]
        failure_method = source[
            source.index("private async Task PostFailureAsync") :
            source.index("private async Task FailAndDisposeIfCurrentAsync")
        ]

        self.assertIn("/api/native/pending-frame/{Uri.EscapeDataString(requestId)}/claim", claim_method)
        self.assertIn('request.Headers.Add("X-Capture-Token", _token);', claim_method)
        self.assertIn("if (response.StatusCode == HttpStatusCode.Conflict) return false;", claim_method)
        self.assertIn('TryGetProperty("request_id"', claim_method)
        self.assertIn("/api/native/pending-frame/{Uri.EscapeDataString(requestId)}/authorize-read", authorize_method)
        self.assertIn('request.Headers.Add("X-Capture-Token", _token);', authorize_method)
        self.assertNotIn("request.Content", authorize_method)
        self.assertIn("HttpCompletionOption.ResponseHeadersRead", authorize_method)
        self.assertIn("if (response.StatusCode == HttpStatusCode.Conflict) return false;", authorize_method)
        self.assertIn("if (response.StatusCode != HttpStatusCode.OK)", authorize_method)
        self.assertIn("return true;", authorize_method)
        self.assertNotIn("ReadAsStringAsync", authorize_method)
        self.assertNotIn("TryGetProperty", authorize_method)
        self.assertIn("/api/native/pending-frame/{Uri.EscapeDataString(requestId)}/fail", failure_method)
        self.assertIn('failureCode is not ("capture_failed" or "encode_failed" or "upload_failed")', failure_method)
        self.assertIn("new { code = failureCode }", failure_method)
        self.assertNotIn("detail", failure_method)
        self.assertNotIn("/api/native/client-ended", source)
        self.assertNotIn("/api/native/stop", source)

    def test_null_poll_does_not_cancel_upload_before_terminal_http_response(self) -> None:
        source = (_WGC / "WgcCapture.cs").read_text(encoding="utf-8")
        main_window = (_WGC / "MainWindow.xaml.cs").read_text(encoding="utf-8")
        callback = source[
            source.index("private async void OnFrameArrived") :
            source.index("private async Task<bool> TryClaimPendingRequestAsync")
        ]
        cancel_method = source[
            source.index("public void CancelPendingRequest()") :
            source.index("private async void OnFrameArrived")
        ]
        dispose_if_current = source[
            source.index("private void DisposeIfCurrentRequest(") :
            source.index("private static bool IsSupportedSize(")
        ]
        pending_poll_start = main_window.index('using var pendingResponse = await GetNativeAsync("/api/native/pending-frame")')
        pending_poll = main_window[
            pending_poll_start : main_window.index("catch (Exception ex)", pending_poll_start)
        ]
        send_start = callback.index('failureCode = "upload_failed";')
        send_section = callback[
            send_start : callback.index("catch (OperationCanceledException)", send_start)
        ]

        self.assertIn("capture.CancelPendingRequest();", pending_poll)
        self.assertIn("if (_disposed || _uploadInFlight) return;", cancel_method)
        self.assertIn("_disposed || _uploadInFlight", dispose_if_current)
        self.assertLess(send_section.index("_uploadInFlight = true;"), send_section.index("sendTask = Http.SendAsync(request, cancellationToken)"))
        self.assertLess(send_section.index("response = await sendTask"), send_section.index("ClearCurrentRequest(exactRequestId))"))
        self.assertIn("_uploadInFlight = false;", send_section)
        self.assertIn("_uploadInFlight = false;", source[
            source.index("private bool ClearCurrentRequest(") :
            source.index("private void DisposeIfCurrentRequest(")
        ])


if __name__ == "__main__":
    unittest.main()
