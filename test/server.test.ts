import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import type { FastifyInstance } from "fastify";
import { createServer } from "../src/server.js";
import { GodotBuildError } from "../src/godot/types.js";
import {
  FakeGodotExporter,
  VALID_PROJECT,
  createZip,
  tempDirectory,
  writeSuccessfulArtifacts,
} from "./helpers.js";

const authorization = { authorization: "Bearer test-admin" };

function multipart(filename: string, contents: Buffer): { payload: Buffer; contentType: string } {
  const boundary = "----godot-test-boundary";
  return {
    payload: Buffer.concat([
      Buffer.from(
        `--${boundary}\r\nContent-Disposition: form-data; name="file"; filename="${filename}"\r\nContent-Type: application/zip\r\n\r\n`,
      ),
      contents,
      Buffer.from(`\r\n--${boundary}--\r\n`),
    ]),
    contentType: `multipart/form-data; boundary=${boundary}`,
  };
}

async function upload(
  app: FastifyInstance,
  filename: string,
  contents: Buffer,
  projectId?: string,
) {
  const body = multipart(filename, contents);
  return app.inject({
    method: "POST",
    url: projectId ? `/admin/api/godot/projects/${projectId}/builds` : "/admin/api/godot/projects",
    headers: { ...authorization, "content-type": body.contentType },
    payload: body.payload,
  });
}

async function waitForBuild(app: FastifyInstance, buildId: string) {
  for (let attempt = 0; attempt < 200; attempt += 1) {
    const response = await app.inject({
      method: "GET",
      url: `/admin/api/godot/builds/${buildId}`,
      headers: authorization,
    });
    const body = response.json();
    if (body.status === "succeeded" || body.status === "failed") return body;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  assert.fail("build did not finish");
}

test("serves admin upload, stable play redirect and Godot Web MIME headers", async (t) => {
  const root = await tempDirectory(t);
  const exporter = new FakeGodotExporter();
  const app = await createServer({
    dataDir: join(root, "data"),
    adminToken: "test-admin",
    exporter,
    logger: false,
  });
  t.after(() => app.close());

  const unauthorized = await app.inject({ method: "GET", url: "/admin/api/godot/projects" });
  assert.equal(unauthorized.statusCode, 401);

  const archive = join(root, "game.zip");
  await createZip(archive, { "Game/project.godot": VALID_PROJECT, "Game/Main.gd": "extends Node" });
  const uploaded = await upload(app, "game.zip", await readFile(archive));
  assert.equal(uploaded.statusCode, 202, uploaded.body);
  const { project, build } = uploaded.json();
  const finished = await waitForBuild(app, build.id);
  assert.equal(finished.status, "succeeded");

  const play = await app.inject({ method: "GET", url: project.playUrl });
  assert.equal(play.statusCode, 302);
  assert.equal(play.headers["cache-control"], "no-store");
  assert.equal(play.headers.location, `/games/godot/${project.id}/${build.id}/index.html`);

  const html = await app.inject({ method: "GET", url: play.headers.location });
  assert.equal(html.statusCode, 200);
  assert.match(html.headers["content-type"] ?? "", /text\/html/);
  assert.match(html.body, /canvas/);

  const wasmPath = `/games/godot/${project.id}/${build.id}/index.wasm`;
  const wasm = await app.inject({ method: "GET", url: wasmPath });
  assert.equal(wasm.statusCode, 200);
  assert.match(wasm.headers["content-type"] ?? "", /application\/wasm/);

  const compressed = await app.inject({
    method: "GET",
    url: wasmPath,
    headers: { "accept-encoding": "gzip" },
  });
  assert.equal(compressed.statusCode, 200);
  assert.equal(compressed.headers["content-encoding"], "gzip");
  assert.match(compressed.headers["content-type"] ?? "", /application\/wasm/);

  const log = await app.inject({
    method: "GET",
    url: `/admin/api/godot/builds/${build.id}/log`,
    headers: authorization,
  });
  assert.equal(log.statusCode, 200);
  assert.match(log.body, /Queued game.zip/);
});

test("a failed replacement upload leaves the stable URL on the old build", async (t) => {
  const root = await tempDirectory(t);
  const exporter = new FakeGodotExporter();
  exporter.handler = async (context, invocation) => {
    if (invocation === 2) throw new GodotBuildError("EXPORT_FAILED", "dependency missing", "export");
    await writeSuccessfulArtifacts(context);
  };
  const app = await createServer({
    dataDir: join(root, "data"),
    adminToken: "test-admin",
    exporter,
    logger: false,
  });
  t.after(() => app.close());

  const firstArchive = join(root, "v1.zip");
  const secondArchive = join(root, "v2.zip");
  await createZip(firstArchive, { "Game/project.godot": VALID_PROJECT });
  await createZip(secondArchive, {
    "Game/project.godot": VALID_PROJECT.replace("Test Game", "Version 2"),
  });
  const first = (await upload(app, "v1.zip", await readFile(firstArchive))).json();
  await waitForBuild(app, first.build.id);
  const originalPlay = await app.inject({ method: "GET", url: first.project.playUrl });

  const secondUpload = await upload(
    app,
    "v2.zip",
    await readFile(secondArchive),
    first.project.id,
  );
  assert.equal(secondUpload.statusCode, 202, secondUpload.body);
  const second = secondUpload.json();
  const failed = await waitForBuild(app, second.build.id);
  assert.equal(failed.status, "failed");
  assert.equal(failed.error.code, "EXPORT_FAILED");

  const currentPlay = await app.inject({ method: "GET", url: first.project.playUrl });
  assert.equal(currentPlay.statusCode, 302);
  assert.equal(currentPlay.headers.location, originalPlay.headers.location);
  const oldHtml = await app.inject({ method: "GET", url: currentPlay.headers.location });
  assert.equal(oldHtml.statusCode, 200);
});
