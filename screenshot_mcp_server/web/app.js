"use strict";

const statusTitle = document.getElementById("status-title");
const statusDetail = document.getElementById("status-detail");
const statusDot = document.getElementById("status-dot");
const sourceLabel = document.getElementById("source-label");
const message = document.getElementById("message");
const nativeButton = document.getElementById("native-button");
const shareButton = document.getElementById("share-button");
const stopButton = document.getElementById("stop-button");
const previewCard = document.getElementById("preview-card");
const preview = document.getElementById("preview");

let localStream = null;
let lastSubmittedRequestId = null;
let inFlightRequestId = null;
let frameUploadController = null;
let firstStateCheck = true;

function showMessage(text) {
  message.textContent = text || "";
}

function setStatus(state) {
  const status = state.status || "idle";
  statusDot.className = "dot";
  statusTitle.textContent = "";
  sourceLabel.textContent = "";

  if (status === "active") {
    statusDot.classList.add("active");
    statusTitle.textContent = "Захват включён";
    statusDetail.textContent = "Источник выбран. Предпросмотр остаётся в браузере; кадр передаётся локально только при запросе MCP.";
    sourceLabel.textContent = state.source ? `Источник: ${state.source}` : "Источник: выбран в системном диалоге браузера";
    shareButton.disabled = true;
    shareButton.textContent = "Источник выбран";
    stopButton.disabled = false;
  } else if (status === "awaiting_consent") {
    statusDot.classList.add("waiting");
    statusTitle.textContent = "Ожидается выбор источника";
    statusDetail.textContent = "Нажмите кнопку ниже и подтвердите окно или экран в системном диалоге браузера.";
    shareButton.disabled = false;
    shareButton.textContent = "Выбрать окно или экран";
    stopButton.disabled = false;
  } else if (status === "paused") {
    statusDot.classList.add("paused");
    statusTitle.textContent = "Наблюдение на паузе";
    statusDetail.textContent = "Захват остановлен, кадр удалён из памяти. Для возобновления вызовите resume_observation в MCP, затем снова выберите источник.";
    shareButton.disabled = true;
    shareButton.textContent = "Сначала возобновите через MCP";
    stopButton.disabled = false;
  } else if (status === "stopped") {
    statusDot.classList.add("stopped");
    statusTitle.textContent = "Сессия остановлена";
    statusDetail.textContent = "Захват выключен, ожидающий запрос и текущий кадр очищены. Для новой сессии вызовите start_observation в MCP.";
    shareButton.disabled = true;
    shareButton.textContent = "Сначала запустите через MCP";
    stopButton.disabled = true;
  } else {
    statusTitle.textContent = "Захват выключен";
    statusDetail.textContent = "Сначала вызовите start_observation через MCP. Эта страница не начинает захват автоматически.";
    shareButton.disabled = true;
    shareButton.textContent = "Сначала запустите через MCP";
    stopButton.disabled = true;
  }
  nativeButton.hidden = !state.native_capture_available;
  nativeButton.disabled = status !== "awaiting_consent" || !state.native_capture_available;
  nativeButton.textContent = status === "active" && state.capture_backend === "wgc"
    ? "Источник выбран в Windows"
    : "Выбрать источник в Windows";
  previewCard.hidden = state.capture_backend === "wgc";
}

function stopLocalStream() {
  if (frameUploadController) {
    frameUploadController.abort();
    frameUploadController = null;
  }
  inFlightRequestId = null;
  const stream = localStream;
  localStream = null;
  preview.srcObject = null;
  if (stream) {
    for (const track of stream.getTracks()) {
      track.onended = null;
      track.stop();
    }
  }
}

async function postJson(path) {
  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
    cache: "no-store",
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(payload.detail || `Локальный сервер вернул HTTP ${response.status}.`);
  }
  return payload;
}

async function beginSharing() {
  showMessage("");
  if (!navigator.mediaDevices || typeof navigator.mediaDevices.getDisplayMedia !== "function") {
    showMessage("Этот браузер не поддерживает системный выбор окна/экрана. Откройте панель в актуальном браузере на том же компьютере.");
    return;
  }
  shareButton.disabled = true;
  try {
    // This API must be called directly from the user's click; no screen access is automatic.
    const stream = await navigator.mediaDevices.getDisplayMedia({
      video: { frameRate: { ideal: 2, max: 5 } },
      audio: false,
    });
    localStream = stream;
    preview.srcObject = stream;
    await preview.play();
    for (const track of stream.getVideoTracks()) {
      track.onended = async () => {
        if (localStream !== stream) return;
        stopLocalStream();
        try { await postJson("/api/client-ended"); } catch (_) { /* session may already be stopped */ }
        await refreshState();
      };
    }
    await postJson("/api/consent");
    showMessage("Источник выбран. Новые кадры не отправляются, пока MCP явно не запросит снимок.");
    await refreshState();
  } catch (error) {
    stopLocalStream();
    showMessage(error && error.name === "NotAllowedError"
      ? "Выбор отменён или разрешение не выдано. Захват остался выключенным."
      : (error.message || "Не удалось начать локальный захват."));
    await refreshState();
  }
}

async function beginNativeCapture() {
  showMessage("");
  nativeButton.disabled = true;
  try {
    const result = await postJson("/api/native/start");
    showMessage(result.already_running
      ? "Нативный помощник уже запущен. Выберите источник в его окне Windows."
      : "Открыт нативный помощник. Выберите окно или экран в системном picker Windows.");
  } catch (error) {
    showMessage(error.message || "Не удалось запустить Windows Graphics Capture.");
  }
  await refreshState();
}

async function stopFromPage() {
  // Local stop must stop the media tracks even if the gateway is already gone.
  stopLocalStream();
  stopButton.disabled = true;
  try {
    await postJson("/api/stop");
    showMessage("Сессия остановлена; последний кадр очищен из памяти.");
  } catch (error) {
    try { await postJson("/api/client-ended"); } catch (_) { /* server is already unreachable */ }
    showMessage(`Браузерный захват остановлен локально; состояние сервера не подтверждено (${error.message || "ошибка связи"}).`);
  }
  await refreshState();
}

async function captureRequestedFrame(requestId) {
  if (!localStream || !requestId || requestId === lastSubmittedRequestId || requestId === inFlightRequestId) return;
  if (preview.readyState < HTMLMediaElement.HAVE_CURRENT_DATA || preview.videoWidth < 1 || preview.videoHeight < 1) return;
  inFlightRequestId = requestId;
  const controller = new AbortController();
  frameUploadController = controller;
  try {
    const originalWidth = preview.videoWidth;
    const originalHeight = preview.videoHeight;
    const scale = Math.min(
      1,
      7680 / originalWidth,
      7680 / originalHeight,
      Math.sqrt(16777216 / (originalWidth * originalHeight)),
    );
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.floor(originalWidth * scale));
    canvas.height = Math.max(1, Math.floor(originalHeight * scale));
    const context = canvas.getContext("2d", { alpha: false });
    context.drawImage(preview, 0, 0, canvas.width, canvas.height);
    const blob = await new Promise((resolve, reject) => {
      canvas.toBlob((value) => value ? resolve(value) : reject(new Error("Не удалось сформировать JPEG-кадр.")), "image/jpeg", 0.90);
    });
    if (blob.size > 8 * 1024 * 1024) throw new Error("Кадр слишком большой для лимита прототипа (8 MiB). Попробуйте выбрать меньшее окно.");
    if (controller.signal.aborted) return;
    const response = await fetch(`/api/frames/${encodeURIComponent(requestId)}`, {
      method: "POST",
      headers: { "Content-Type": "image/jpeg" },
      body: blob,
      cache: "no-store",
      signal: controller.signal,
    });
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new Error(payload.detail || `Кадр не принят (HTTP ${response.status}).`);
    }
    lastSubmittedRequestId = requestId;
    showMessage(`Один кадр ${canvas.width}×${canvas.height} передан локальному MCP-серверу.`);
  } catch (error) {
    if (error && error.name === "AbortError") return;
    // A fresh MCP request has a new ID; don't retry a rejected request indefinitely.
    lastSubmittedRequestId = requestId;
    showMessage(error.message || "Не удалось передать запрошенный кадр.");
  } finally {
    if (frameUploadController === controller) frameUploadController = null;
    if (inFlightRequestId === requestId) inFlightRequestId = null;
  }
}

async function refreshState() {
  try {
    const response = await fetch("/api/state", { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const state = await response.json();
    setStatus(state);
    if (state.status !== "active" && localStream) stopLocalStream();
    if (firstStateCheck) {
      firstStateCheck = false;
      // A reload destroys the browser stream. Don't leave a phantom active session behind.
      if (state.status === "active" && state.capture_backend !== "wgc" && !localStream) {
        try { await postJson("/api/client-ended"); } catch (_) { /* status will be refreshed next tick */ }
      }
    }
    if (state.status === "active" && localStream) {
      const pendingResponse = await fetch("/api/pending-frame", { cache: "no-store" });
      if (pendingResponse.ok) {
        const pending = await pendingResponse.json();
        // Keep state refresh independent so pause/stop can abort a slow upload.
        void captureRequestedFrame(pending.request_id);
      }
    }
    return state.revision;
  } catch (error) {
    stopLocalStream();
    statusTitle.textContent = "Локальный сервер недоступен";
    statusDetail.textContent = "Браузерный захват остановлен локально. Проверьте, что MCP-сервер запущен на этом компьютере и страница открыта по адресу 127.0.0.1.";
    statusDot.className = "dot stopped";
    shareButton.disabled = true;
    stopButton.disabled = true;
    showMessage("Связь с локальным шлюзом потеряна; видеоисточник выключен.");
    return null;
  }
}

shareButton.addEventListener("click", beginSharing);
nativeButton.addEventListener("click", beginNativeCapture);
stopButton.addEventListener("click", stopFromPage);
window.addEventListener("pagehide", () => {
  const hadBrowserStream = Boolean(localStream);
  stopLocalStream();
  if (hadBrowserStream) {
    try {
      if (navigator.sendBeacon) navigator.sendBeacon("/api/client-ended", new Blob([""], { type: "text/plain" }));
    } catch (_) { /* browser tracks are still stopped locally */ }
  }
});

async function poll() {
  while (true) {
    const revision = await refreshState();
    if (!Number.isSafeInteger(revision) || revision < 0) {
      await new Promise((resolve) => window.setTimeout(resolve, 1000));
      continue;
    }
    try {
      // This carries no state or frame data. Every wake-up is followed by an authoritative /api/state read.
      const response = await fetch(`/api/events?since=${encodeURIComponent(revision)}`, { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const signal = await response.json();
      if (!Number.isSafeInteger(signal.revision) || signal.revision < 0) throw new Error("Invalid local event signal.");
    } catch (_) {
      // Transient gateway errors retry slowly; normal state changes use the server-side long-poll wake-up.
      await new Promise((resolve) => window.setTimeout(resolve, 1000));
    }
  }
}

poll();
