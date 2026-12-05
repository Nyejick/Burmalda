# MCP host image-forwarding gate

## What the local test checks

Run the focused test from the repository root:

```bash
.venv/bin/python -m unittest discover -s tests -p 'test_mcp_image_content.py' -v
```

It calls the existing FastMCP tools with a synthetic JPEG and checks that both `get_current_frame` and `request_region_crop` produce an MCP `ImageContent` block with `mimeType: image/jpeg` and a decodable JPEG payload. For the fresh-frame tool it also checks that the returned bytes equal the normalized frame supplied to the observation manager.

This proves the local tool implementation and FastMCP result conversion expose image content. It does **not** prove that a separate MCP host transmits that content to its vision model, nor test stdio transport behavior in a real host, capture permissions, or Cue compatibility.

## Exact host-side pass/fail gate

Use the target host with its actual MCP connection and a vision-capable model. This prototype expects the MCP server and the local capture page to run on the same computer; the gateway is loopback-only, so a remote/cloud host cannot reach that local gateway just because it can launch or call an MCP tool.

1. Put a newly generated, non-sensitive nonce (for example, `BLUE KITE 5831`) and a known set of simple shapes on a disposable test window. Keep the nonce out of the model prompt.
2. Connect the host to `screenshot_mcp_server-server` over local stdio, call `start_observation`, open the returned capture page on that same computer, and select/approve only the disposable test window using the available OS or browser picker.
3. Call `get_current_frame`. If the host exposes raw tool results, verify that the result contains image content (`type: image`, `mimeType: image/jpeg`) rather than only text or metadata.
4. In the same host conversation/tool-result context, ask the model to report the exact nonce and count the shapes shown in the shared window. Do not include the nonce or answer in the prompt.

**Pass** only if the model returns the nonce exactly and the correct shape count from the current frame, with the MCP call’s image result available in that turn. A tool panel merely displaying an image, a successful server call, or a generic answer is not enough. If this fails, distinguish a host that drops image content from a model/host configuration that has no vision input; either way, image forwarding is not verified. Stop observation when finished.

No live test against Cue is included here. Treat Cue forwarding as **unverified** until this gate passes in the actual Cue host configuration and deployment intended for use.
