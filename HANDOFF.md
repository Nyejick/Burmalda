# Screen Observation — WIP handoff

## Состав кандидата
Кандидат подготовлен из актуального checkout на `Windows computer`. Повторная read-only инвентаризация исходного дерева: 143 файла, 54,309,574 байта, reparse points не обнаружены. Перед копированием исключены 8 файлов `.dotnet-home` (2 437 байт) и 59 generated/cache-файлов с неоднозначными phone-/IP-like совпадениями сканера (52,792,394 байта). Остались 76 файлов исходного дерева общей длиной 1,514,743 байта; этот `HANDOFF.md` добавлен только в staging-копию. Полный перечень включённых и исключённых путей находится в `MANIFEST.json` на уровне ZIP.

Повторный scan дал 59 generated/cache-файлов вместо предварительной оценки 50; текущий список консервативно исключён по согласованному правилу, без вывода самих совпадений. В исходнике ничего не редактировалось. Подтверждённых реальных личных телефонных номеров в текстовых кандидатах не найдено, поэтому staging-redaction не потребовалась.

## Что проверено
- Сверены количество/размеры исходных файлов, отсутствие reparse points, ключевые README/сборочные инструкции и тестовые команды.
- Повторный scan всех файлов на распознаваемые credential/token/private-key форматы и credential assignments: совпадений не найдено; email-like совпадений — 0. В текстовых кандидатах строгий 10–15-значный phone scan дал 0 совпадений; значения совпадений не выводились.
- `screenshot_mcp_server/web/app.js:182` проверена: число относится к вычислению масштабирования изображения по лимиту пикселей.
- Не выполнялись тесты Python, .NET build/package, live WGC/picker smoke test или проверка пересылки image content в Cue. Не проводились полный ручной аудит всей логики кода и production security review.

## Документированные команды (не выполнены в этой среде)
Из корня проекта после установки Python-зависимостей:

```bash
python -m unittest discover -s tests -v
python -m unittest discover -s perception_eval/tests -v
```

Сборка WGC helper под Windows из корня проекта:

```powershell
.\native\WgcHelper\build.ps1 -Configuration Release
```

Документированная альтернативная команда:

```powershell
dotnet build .\native\WgcHelper\WgcHelper.csproj -c Release
```

Документированная упаковка helper в wheel после Release build:

```powershell
.\native\WgcHelper\package-wheel.ps1 -Configuration Release
```

Наличие и точный синтаксис команд сверены по `README.md`, `native/WgcHelper/BUILDING.md`, `native/WgcHelper/README.md`, `docs/USER_GUIDE_RU.md`, `perception_eval/README.md` и `pyproject.toml`. На компьютере не найден Python; `dotnet` launcher присутствует, но .NET SDK не установлен. Поэтому команды выше являются подтверждёнными документацией, а не выполненными проверками.

## Ограничения и блокеры
- Для Python-тестов нужен Python 3.10–3.12 и зависимости проекта; в этой среде Python отсутствует.
- Для WGC helper нужен .NET 8 SDK и Desktop Runtime; SDK отсутствует, build/package не проверены.
- Live WGC не запускался: окно вручную не выбиралось, pending frame request не создавался, кадр/JPEG не захватывался, не отправлялся, не сохранялся и не показывался. Реальная поддержка picker, устройства и нативного frame extraction остаётся непроверенной.
- Проект начинает захват выключенным; требуется явный выбор источника пользователем. В WGC кадр передаётся только для ожидающего запроса MCP; gateway рассчитан на loopback и локальный MCP host на том же компьютере. Не использовать сетевой bind или туннель.
- Пересылка image content конкретным MCP host/Cue не подтверждена; соответствующий compatibility gate остаётся непроверенным.
- Автотесты, описанные в README, используют синтетические данные и не заменяют Windows/WGC/Cue-host проверки.

## Границы этой передачи
Это внутренний WIP-пакет для дальнейшей проверки/передачи Integrator-у. GitHub upload не выполнялся. Исходник, backups, ACL и прежний `publish-review` не менялись; запись на `E:\git` не выполнялась.