import assert from "node:assert/strict";
import { readFile, readdir } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { GodotBuildService } from "../src/godot/service.js";
import { createZip, godotWebEntries, tempDirectory, VALID_PROJECT } from "./helpers.js";

async function archiveAt(root: string, name: string, title = "Test Game"): Promise<string> {
  const archive = join(root, "incoming", name);
  await createZip(archive, {
    ...godotWebEntries("Game", title),
    "Game/assets/data.json": '{"ok":true}',
  });
  return archive;
}

test("publishes an uploaded Godot Web package without an engine", async (t) => {
  const root = await tempDirectory(t);
  const service = new GodotBuildService({ dataDir: join(root, "data") });
  await service.init();
  const archive = await archiveAt(root, "game.zip");

  const { project, build } = await service.enqueueArchive({
    temporaryArchivePath: archive,
    originalFilename: "game.zip",
  });
  await service.waitForIdle();

  const finished = service.getBuild(build.id);
  const current = service.getProject(project.id);
  assert.equal(finished.status, "succeeded");
  assert.equal(finished.stage, "complete");
  assert.equal(finished.engineVersion, "prebuilt-web");
  assert.equal(current.currentBuildId, build.id);
  assert.equal(current.name, "Test Game");
  assert.match(
    await readFile(join(root, "data", "releases", project.id, build.id, "index.html"), "utf8"),
    /canvas/,
  );
  assert.equal((await readFile(join(root, "data", "releases", project.id, build.id, "index.wasm.gz"))).length > 0, true);
  assert.equal(await readFile(join(root, "data", "uploads", project.id, `${build.id}.zip`)).then(() => "kept"), "kept");
  assert.deepEqual(await readdir(join(root, "data", "work")), []);
  assert.match(await service.readBuildLog(build.id), /no engine required/);
});

test("keeps the previous playable release when a replacement package is invalid", async (t) => {
  const root = await tempDirectory(t);
  const service = new GodotBuildService({ dataDir: join(root, "data") });
  await service.init();

  const first = await service.enqueueArchive({
    temporaryArchivePath: await archiveAt(root, "v1.zip"),
    originalFilename: "v1.zip",
  });
  await service.waitForIdle();
  const invalidEntries = godotWebEntries("Game", "Version 2");
  delete invalidEntries["Game/index.pck"];
  const invalidArchive = join(root, "incoming", "v2.zip");
  await createZip(invalidArchive, invalidEntries);
  const second = await service.enqueueArchive({
    temporaryArchivePath: invalidArchive,
    originalFilename: "v2.zip",
    projectId: first.project.id,
  });
  await service.waitForIdle();

  const project = service.getProject(first.project.id);
  assert.equal(project.currentBuildId, first.build.id);
  assert.equal(project.latestBuildId, second.build.id);
  assert.equal(service.getBuild(first.build.id).status, "succeeded");
  assert.equal(service.getBuild(second.build.id).status, "failed");
  assert.equal(service.getBuild(second.build.id).stage, "validation");
  assert.equal(service.getBuild(second.build.id).error?.code, "INVALID_GODOT_WEB_PACKAGE");
  await assert.rejects(
    readFile(join(root, "data", "releases", project.id, second.build.id, "index.html")),
    { code: "ENOENT" },
  );
});

test("rejects source projects and packages without a Web entrypoint", async (t) => {
  const root = await tempDirectory(t);
  const service = new GodotBuildService({ dataDir: join(root, "data") });
  await service.init();
  const sourceArchive = join(root, "incoming", "source.zip");
  await createZip(sourceArchive, { "Game/project.godot": VALID_PROJECT, "Game/Main.gd": "extends Node" });
  const source = await service.enqueueArchive({
    temporaryArchivePath: sourceArchive,
    originalFilename: "source.zip",
  });
  await service.waitForIdle();
  assert.equal(service.getBuild(source.build.id).error?.code, "SOURCE_PROJECT_NOT_SUPPORTED");
  assert.equal(service.getCurrentRelease(source.project.id), null);

  const invalidArchive = join(root, "incoming", "invalid.zip");
  await createZip(invalidArchive, { "README.txt": "not a Web package" });
  const invalid = await service.enqueueArchive({
    temporaryArchivePath: invalidArchive,
    originalFilename: "invalid.zip",
    projectId: source.project.id,
  });
  await service.waitForIdle();
  assert.equal(service.getBuild(invalid.build.id).error?.code, "INVALID_GODOT_WEB_PACKAGE");
  assert.equal(service.getCurrentRelease(source.project.id), null);
});
