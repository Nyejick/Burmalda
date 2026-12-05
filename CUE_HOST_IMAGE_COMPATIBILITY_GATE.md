# Cue host image-forwarding compatibility gate

## What the local protocol test establishes

Run the focused test from the repository root:

```bash
.venv/bin/python -m unittest discover -s tests -p 'test_mcp_protocol_image_content.py' -v
```

The test uses the MCP SDK's in-memory client/server session to call the existing `get_current_frame` and `request_region_crop` tools. It checks that each MCP response contains one `ImageContent` block with `type: image`, `mimeType: image/jpeg`, valid base64 JPEG bytes, and the expected dimensions. It also checks that the fresh-frame payload matches the normalized frame submitted to the observation manager.

This is a local MCP protocol/result-path test, not a test of stdio transport in Cue or of whether Cue forwards image content into a vision model. It does not establish Cue compatibility.

## Required Cue-host test

Run this gate in the actual Cue host configuration and deployment intended for use. Use a local Cue host and the MCP server on the same computer as the capture page; this prototype's capture gateway is bound to loopback (`127.0.0.1`), so a remote/cloud host cannot reach the local gateway merely by calling the MCP tool.

1. Prepare a disposable, non-sensitive test window showing a newly generated random nonce (for example, `COPPER FINCH 2749`) and a known number of simple, clearly separated shapes. Do not put the nonce or answer in the Cue prompt.
2. Connect the actual Cue host to `screenshot_mcp_server-server` using the intended local stdio configuration. Record the Cue app/build, operating system, MCP connection configuration, and vision-capable model/configuration used.
3. In Cue, call `start_observation`, open its returned capture page on the same computer, and explicitly select and approve only the disposable test window using the available OS or browser picker.
4. Call `get_current_frame` from Cue. If Cue exposes the raw tool result, confirm the result includes an image block (`type: image`, `mimeType: image/jpeg`), not only text or frame metadata.
5. In the same Cue conversation/tool-result context, ask the model to report the exact nonce and count the shapes in the shared window. The prompt must not reveal the nonce or count.
6. Call `stop_observation` when the test is complete.

**Pass only if** the image result is available to the model in that Cue turn and the model returns both the exact nonce and the correct shape count from the current frame. A successful MCP call, an image preview in a tool panel, a text-only result, or a generic response is not a pass. If the model cannot see the image or the answer is wrong, record the gate as failed/unverified and distinguish a missing vision capability from image forwarding where Cue's diagnostics allow it.

Record the outcome and supporting evidence for the exact Cue build/configuration tested. A pass applies only to that tested setup; do not generalize it to other Cue releases, host modes, or deployments without testing them too.

## Current status

**Not run against a live Cue host; Cue image forwarding remains unverified.** The local protocol test above does not change that status, and no Cue compatibility claim is made by this document.
