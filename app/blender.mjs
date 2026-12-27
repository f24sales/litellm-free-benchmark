// Pi extension for the in-container Blender service. No endpoint comes from a prompt.
const url = "http://127.0.0.1:8000/mcp";
const allowed = new Set(["look", "get_addon_status", "get_scene_info", "get_object_info", "get_viewport_screenshot", "execute_blender_code"]);

async function responseMessage(response, id) {
  if (!response.headers.get("content-type")?.includes("text/event-stream")) return response.json();
  let buffer = "";
  for await (const chunk of response.body.pipeThrough(new TextDecoderStream())) {
    buffer += chunk;
    const events = buffer.split(/\r?\n\r?\n/);
    buffer = events.pop();
    for (const event of events) {
      const data = event.split(/\r?\n/).filter(s => s.startsWith("data:")).map(s => s.slice(5)).join("\n");
      if (!data) continue;
      const message = JSON.parse(data);
      if (message.id === id) return message;
    }
  }
  throw Error("Blender MCP response ended early");
}

export async function connect() {
  let seq = 0;
  const headers = {"Content-Type": "application/json", Accept: "application/json, text/event-stream"};
  async function rpc(method, params, signal, notify = false) {
    const id = notify ? undefined : ++seq;
    const response = await fetch(url, {
      method: "POST", redirect: "error", headers, signal,
      body: JSON.stringify({jsonrpc: "2.0", id, method, params})
    });
    if (!response.ok) throw Error("Blender MCP HTTP " + response.status);
    if (method === "initialize" && response.headers.has("mcp-session-id")) {
      headers["Mcp-Session-Id"] = response.headers.get("mcp-session-id");
    }
    if (notify) return response.body?.cancel();
    const message = await responseMessage(response, id);
    if (message.id !== id || message.error) throw Error(message.error?.message || "Unexpected Blender MCP response");
    return message.result;
  }
  const startup = AbortSignal.timeout(20000);
  const info = await rpc("initialize", {
    protocolVersion: "2025-03-26", capabilities: {}, clientInfo: {name: "benchmark-pi", version: "1"}
  }, startup);
  headers["MCP-Protocol-Version"] = info.protocolVersion;
  await rpc("notifications/initialized", {}, startup, true);
  const tools = [];
  let cursor;
  do {
    const page = await rpc("tools/list", {cursor}, startup);
    tools.push(...page.tools.filter(tool => allowed.has(tool.name)));
    cursor = page.nextCursor;
  } while (cursor);
  for (const required of ["get_scene_info", "execute_blender_code"]) {
    if (!tools.some(tool => tool.name === required)) throw Error("Missing Blender MCP tool: " + required);
  }
  return {
    tools,
    call: (name, args, signal) => rpc("tools/call", {name, arguments: args}, signal),
    async close() {
      if (headers["Mcp-Session-Id"]) {
        await fetch(url, {method: "DELETE", redirect: "error", headers, signal: AbortSignal.timeout(3000)}).catch(() => {});
      }
    }
  };
}

export default async function blender(pi) {
  const client = await connect();
  pi.on("session_shutdown", () => client.close());
  for (const tool of client.tools) {
    pi.registerTool({
      name: "blender_" + tool.name, label: "Blender · " + tool.name,
      description: tool.description || tool.name, parameters: tool.inputSchema,
      async execute(_id, args, signal) {
        const result = await client.call(tool.name, args, signal);
        const content = result.content.filter(item => ["text", "image"].includes(item.type));
        if (result.isError) throw Error(content.find(item => item.type === "text")?.text || "Blender tool failed");
        return {content, details: {tool: tool.name}};
      }
    });
  }
}
