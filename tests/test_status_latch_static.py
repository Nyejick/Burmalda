#!/usr/bin/env python3
"""Static contract for the WGC helper UI error-status latch.

Reads only MainWindow.xaml.cs under the project root. No patch utility,
previous patch fixture, project execution, build, helper, or capture is required.
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path


def method_body(source: str, signature: str) -> str:
    """Return a C# method body while ignoring braces inside strings/comments."""
    start = source.index(signature)
    opening = source.index("{", start)
    depth = 0
    i = opening
    state = "code"
    while i < len(source):
        ch = source[i]
        nxt = source[i + 1] if i + 1 < len(source) else ""
        if state == "code":
            if ch == '"':
                state = "string"
            elif ch == "'":
                state = "char"
            elif ch == "/" and nxt == "/":
                state = "line_comment"
                i += 1
            elif ch == "/" and nxt == "*":
                state = "block_comment"
                i += 1
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return source[opening + 1 : i]
        elif state == "string":
            if ch == "\\":
                i += 1
            elif ch == '"':
                state = "code"
        elif state == "char":
            if ch == "\\":
                i += 1
            elif ch == "'":
                state = "code"
        elif state == "line_comment":
            if ch in "\r\n":
                state = "code"
        elif state == "block_comment":
            if ch == "*" and nxt == "/":
                state = "code"
                i += 1
        i += 1
    raise AssertionError(f"Unclosed method body: {signature}")


def require_guarded_assignment(body: str, assignment_pattern: str, label: str) -> None:
    pattern = re.compile(
        r"if\s*\(\s*!_statusErrorLatched\s*\)\s*\{\s*"
        + assignment_pattern,
        re.DOTALL,
    )
    assert pattern.search(body), f"{label} status assignment must remain guarded by the latch"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--project-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Project root containing native/WgcHelper/MainWindow.xaml.cs",
    )
    args = parser.parse_args()
    source_path = args.project_root / "native" / "WgcHelper" / "MainWindow.xaml.cs"
    source = source_path.read_text(encoding="utf-8-sig")

    assert source.count("private bool _statusErrorLatched;") == 1, "Latch field must appear once"
    assert source.count("_statusErrorLatched = true;") == 1, "Error latch must be set exactly once"
    assert source.count("_statusErrorLatched = false;") == 1, "Latch must reset exactly once"

    picker = method_body(source, "private async void PickButton_Click(")
    error_text = 'StatusText.Text = $"Не удалось начать WGC: {ex.Message}. Можно использовать браузерный fallback.";'
    success_text = 'StatusText.Text = "Источник выбран и подтверждён. Ожидается запрос get_current_frame; WGC пока не запущен.";'
    ordered_tokens = (
        "StatusText.Text = $\"Выбран источник: {item.DisplayName}. Подтверждаем локальную сессию…\";",
        "candidate = new WgcCapture(item, _gatewayUrl, _token, ReportStatus);",
        'await PostNativeAsync("/api/native/consent");',
        "authorized = true;",
        "_capture = candidate;",
        "_statusErrorLatched = false;",
        success_text,
    )
    positions = [picker.index(token) for token in ordered_tokens]
    assert positions == sorted(positions), (
        "Expected transient status -> WGC init -> consent -> authorization -> capture install "
        "-> latch reset -> normal success status"
    )
    assert "_statusErrorLatched = true;" in picker, "Picker/init/consent failure must latch the error"
    assert picker.index("_statusErrorLatched = true;") < picker.index(error_text), (
        "The error latch must be set before the error message is displayed"
    )
    assert picker.count("_statusErrorLatched = false;") == 1, "Reset must occur only on successful consent"

    poll = method_body(source, "private async Task PollGatewayAsync(")
    require_guarded_assignment(
        poll,
        r'StatusText\.Text\s*=\s*"Наблюдение на паузе\.[^\n]*?"\s*;',
        "Paused",
    )
    require_guarded_assignment(
        poll,
        r'StatusText\.Text\s*=\s*"Ожидается выбор окна или экрана[^\n]*?"\s*;',
        "Awaiting consent",
    )
    require_guarded_assignment(
        poll,
        r'StatusText\.Text\s*=\s*\$"Связь с локальным шлюзом потеряна \(\{ex\.Message\}\); WGC остановлен\."\s*;',
        "Gateway-lost",
    )

    print("PASS: UI errors stay latched against poll updates and reset only after successful consent/capture installation.")


if __name__ == "__main__":
    main()
