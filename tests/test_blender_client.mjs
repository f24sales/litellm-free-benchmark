import assert from "node:assert/strict";
import test from "node:test";
import blender, {connect} from "../app/blender.mjs";

test("Pi initializes one MCP session and exposes the local Blender tools", async t => {
  const calls = [], tools = {}, hooks = {};
  const names = ["get_scene_info", "execute_blender_code", "look", "render_cloud"];
  t.mock.method(globalThis, "fetch", async (url, opts) => {
    assert.equal(url, "http://127.0.0.1:8000/mcp");
    if (opts.method === "DELETE") return new Response(null, {status: 204});
    const {id, method, params} = JSON.parse(opts.body);
    calls.push(method);
    if (method === "initialize") return Response.json({id, result:{protocolVersion:"2025-03-26"}},
      {headers: {"mcp-session-id":"fixture"}});
    assert.equal(opts.headers["Mcp-Session-Id"], "fixture");
    if (method === "notifications/initialized") return new Response(null, {status:202});
    if (method === "tools/list") return Response.json({id, result:{tools:names.map(name => ({
      name, inputSchema:{type:"object",properties:{}}
    }))}});
    assert.equal(params.name, "get_scene_info");
    const result = {content:[{type:"text",text:"Scene"}]};
    return new Response("data: " + JSON.stringify({id, result}) + "\r\n\r\n",
                        {headers: {"content-type":"text/event-stream"}});
  });
  await blender({on:(name, fn) => hooks[name] = fn, registerTool:tool => tools[tool.name] = tool});
  assert.equal(tools.blender_render_cloud, undefined);
  const scene = await tools.blender_get_scene_info.execute("call", {});
  assert.equal(scene.content[0].text, "Scene");
  assert.deepEqual(calls, ["initialize", "notifications/initialized", "tools/list", "tools/call"]);
  await hooks.session_shutdown();
  names.splice(1,1);
  await assert.rejects(connect(), /execute_blender_code/);
});
