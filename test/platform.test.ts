import assert from "node:assert/strict";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import type { FastifyInstance } from "fastify";
import { createServer } from "../src/server.js";
import type { EngineBuildAdapter, EngineBuildContext } from "@ai-creative-day/engine-sdk";
import { UnrealSessionManager } from "../src/unreal/session-manager.js";
import type { UnrealProcessLauncher } from "../src/unreal/session-types.js";
import { FakeGodotExporter, VALID_PROJECT, createZip, tempDirectory } from "./helpers.js";

const authorization = { authorization: "Bearer platform-admin" };

function multipart(filename: string, contents: Buffer) {
  const boundary = "----platform-test";
  return {
    payload: Buffer.concat([
      Buffer.from(`--${boundary}\r\nContent-Disposition: form-data; name="file"; filename="${filename}"\r\nContent-Type: application/zip\r\n\r\n`),
      contents,
      Buffer.from(`\r\n--${boundary}--\r\n`),
    ]),
    contentType: `multipart/form-data; boundary=${boundary}`,
  };
}

async function upload(app: FastifyInstance, archive: string) {
  const body = multipart(`${archive.split(/[\\/]/).pop()}`, await readFile(archive));
  return app.inject({
    method: "POST",
    url: "/admin/api/projects",
    headers: { ...authorization, "content-type": body.contentType },
    payload: body.payload,
  });
}

async function waitForBuild(app: FastifyInstance, engine: string, buildId: string) {
  for (let attempt = 0; attempt < 300; attempt += 1) {
    const response = await app.inject({
      method: "GET",
      url: `/admin/api/builds/${engine}/${buildId}`,
      headers: authorization,
    });
    const build = response.json();
    if (build.status === "succeeded" || build.status === "failed") return build;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  assert.fail("build did not finish");
}

async function writeUnity(context: EngineBuildContext): Promise<void> {
  await mkdir(join(context.outputDir, "Build"), { recursive: true });
  await Promise.all([
    writeFile(join(context.outputDir, "index.html"), "<canvas id=\"unity-canvas\"></canvas>"),
    writeFile(join(context.outputDir, "Build", "game.wasm"), "wasm"),
    writeFile(join(context.outputDir, "Build", "game.data"), "data"),
    writeFile(join(context.outputDir, "Build", "game.loader.js"), "loader"),
    writeFile(join(context.outputDir, "Build", "game.framework.js"), "framework"),
  ]);
}

const unityAdapter: EngineBuildAdapter = {
  build: async (context) => {
    await writeUnity(context);
    return { artifactDir: context.outputDir, entrypoint: "index.html", runtime: "web", logFile: context.logFile };
  },
};
const unrealAdapter: EngineBuildAdapter = {
  build: async (context) => {
    await mkdir(join(context.outputDir, "Windows"), { recursive: true });
    await writeFile(join(context.outputDir, "Windows", "Demo.exe"), "game");
    return {
      artifactDir: context.outputDir,
      entrypoint: "Windows/Demo.exe",
      runtime: "win64-pixel-streaming",
      logFile: context.logFile,
    };
  },
};

test("unified upload dispatches all engines and serves Web and Pixel Streaming entrypoints", async (t) => {
  const root = await tempDirectory(t);
  const launcher: UnrealProcessLauncher = {
    start: async () => ({ stop: async () => {} }),
  };
  const sessions = new UnrealSessionManager({
    dataDir: join(root, "data", "unreal"),
    nodes: [{
      id: "gpu-1",
      playerUrl: "https://gpu.example.test/player",
      streamerUrl: "ws://127.0.0.1:9000",
      readyUrl: "http://127.0.0.1:8000/health",
    }],
    launcher,
    readyProbe: async () => {},
    sweepIntervalMs: 60_000,
  });
  const app = await createServer({
    dataDir: join(root, "data"),
    adminToken: "platform-admin",
    exporter: new FakeGodotExporter(),
    unityAdapter,
    unrealAdapter,
    unrealSessionManager: sessions,
    logger: false,
  });
  t.after(() => app.close());

  const godotArchive = join(root, "godot.zip");
  const unityArchive = join(root, "unity.zip");
  const unrealArchive = join(root, "unreal.zip");
  await createZip(godotArchive, { "Game/project.godot": VALID_PROJECT });
  await createZip(unityArchive, {
    "Game/ProjectSettings/ProjectVersion.txt": "m_EditorVersion: 6000.3.0f1",
    "Game/ProjectSettings/ProjectSettings.asset": "productName: Unity Demo",
    "Game/Assets/Main.unity": "scene",
  });
  await createZip(unrealArchive, { "Demo/Demo.uproject": JSON.stringify({ EngineAssociation: "5.8" }) });

  const godotUpload = await upload(app, godotArchive);
  const unityUpload = await upload(app, unityArchive);
  const unrealUpload = await upload(app, unrealArchive);
  assert.equal(godotUpload.statusCode, 202, godotUpload.body);
  assert.equal(unityUpload.statusCode, 202, unityUpload.body);
  assert.equal(unrealUpload.statusCode, 202, unrealUpload.body);
  const godotResult = godotUpload.json();
  const unityResult = unityUpload.json();
  const unrealResult = unrealUpload.json();
  assert.equal(godotResult.build.engine, "godot");
  assert.equal(unityResult.build.engine, "unity");
  assert.equal(unrealResult.build.engine, "unreal");
  assert.equal((await waitForBuild(app, "godot", godotResult.build.id)).status, "succeeded");
  assert.equal((await waitForBuild(app, "unity", unityResult.build.id)).status, "succeeded");
  assert.equal((await waitForBuild(app, "unreal", unrealResult.build.id)).status, "succeeded");

  const unityPlay = await app.inject({ method: "GET", url: unityResult.project.playUrl });
  assert.equal(unityPlay.statusCode, 302);
  assert.equal(
    unityPlay.headers.location,
    `/games/unity/${unityResult.project.id}/${unityResult.build.id}/index.html`,
  );
  const wasm = await app.inject({
    method: "GET",
    url: `/games/unity/${unityResult.project.id}/${unityResult.build.id}/Build/game.wasm`,
  });
  assert.equal(wasm.statusCode, 200);
  assert.match(wasm.headers["content-type"] ?? "", /application\/wasm/);

  const unrealPlay = await app.inject({ method: "GET", url: unrealResult.project.playUrl });
  assert.equal(unrealPlay.statusCode, 200);
  assert.match(unrealPlay.body, /开始试玩/);
  assert.match(unrealPlay.body, /排队中/);
  const privateArtifact = await app.inject({
    method: "GET",
    url: `/games/unreal/${unrealResult.project.id}/${unrealResult.build.id}/Windows/Demo.exe`,
  });
  assert.equal(privateArtifact.statusCode, 404);

  const sessionResponse = await app.inject({
    method: "POST",
    url: `/api/unreal/projects/${unrealResult.project.id}/sessions`,
  });
  assert.equal(sessionResponse.statusCode, 201, sessionResponse.body);
  const session = sessionResponse.json();
  let ready;
  for (let attempt = 0; attempt < 100; attempt += 1) {
    const response = await app.inject({
      method: "GET",
      url: `/api/unreal/sessions/${session.session.id}`,
      headers: { "x-session-token": session.controlToken },
    });
    ready = response.json();
    if (ready.status === "ready") break;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  assert.equal(ready.status, "ready");
  assert.equal(ready.playerUrl, "https://gpu.example.test/player");

  const projects = await app.inject({ method: "GET", url: "/admin/api/projects", headers: authorization });
  assert.equal(projects.json().projects.length, 3);
  await app.inject({
    method: "DELETE",
    url: `/api/unreal/sessions/${session.session.id}`,
    headers: { "x-session-token": session.controlToken },
  });
});

test("unified upload reports validation errors with a stage", async (t) => {
  const root = await tempDirectory(t);
  const sessions = new UnrealSessionManager({ dataDir: join(root, "unreal"), nodes: [] });
  const app = await createServer({
    dataDir: join(root, "data"),
    adminToken: "platform-admin",
    unrealSessionManager: sessions,
    logger: false,
  });
  t.after(() => app.close());
  const unknown = join(root, "unknown.zip");
  await createZip(unknown, { "README.txt": "not a game project" });
  const response = await upload(app, unknown);
  assert.equal(response.statusCode, 400);
  assert.equal(response.json().code, "ENGINE_NOT_DETECTED");
  assert.equal(response.json().stage, "validation");
});
