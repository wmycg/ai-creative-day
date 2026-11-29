import assert from "node:assert/strict";
import { mkdir, readFile, readdir, writeFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { GodotBuildService } from "../src/godot/service.js";
import { GodotBuildError } from "../src/godot/types.js";
import {
  FakeGodotExporter,
  VALID_PROJECT,
  createZip,
  tempDirectory,
  writeSuccessfulArtifacts,
} from "./helpers.js";

async function archiveAt(root: string, name: string, contents = VALID_PROJECT): Promise<string> {
  const archive = join(root, "incoming", name);
  await createZip(archive, {
    "Game/project.godot": contents,
    "Game/Main.gd": "extends Node",
    "Game/.godot/cache.txt": "stale cache",
  });
  return archive;
}

test("builds an isolated copy and publishes versioned artifacts", async (t) => {
  const root = await tempDirectory(t);
  const exporter = new FakeGodotExporter();
  const service = new GodotBuildService({ dataDir: join(root, "data"), exporter });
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
  assert.equal(current.currentBuildId, build.id);
  assert.equal(current.name, "Test Game");
  assert.equal(exporter.contexts.length, 1);
  assert.notEqual(exporter.contexts[0].projectDir, join(root, "data", "uploads"));
  assert.equal(
    await readFile(
      join(root, "data", "releases", project.id, build.id, "index.html"),
      "utf8",
    ).then((html) => html.includes("canvas")),
    true,
  );
  assert.match(await readFile(join(root, "data", "uploads", project.id, `${build.id}.zip`)).then(() => "kept"), /kept/);
  assert.deepEqual(await readdir(join(root, "data", "work")), []);
  assert.match(await service.readBuildLog(build.id), /Published/);
});

test("keeps the previous playable release when a new export fails", async (t) => {
  const root = await tempDirectory(t);
  const exporter = new FakeGodotExporter();
  exporter.handler = async (context, invocation) => {
    if (invocation === 2) throw new GodotBuildError("EXPORT_FAILED", "missing dependency", "export");
    await writeSuccessfulArtifacts(context);
  };
  const service = new GodotBuildService({ dataDir: join(root, "data"), exporter });
  await service.init();

  const first = await service.enqueueArchive({
    temporaryArchivePath: await archiveAt(root, "v1.zip"),
    originalFilename: "v1.zip",
  });
  await service.waitForIdle();
  const second = await service.enqueueArchive({
    temporaryArchivePath: await archiveAt(root, "v2.zip", VALID_PROJECT.replace("Test Game", "Version 2")),
    originalFilename: "v2.zip",
    projectId: first.project.id,
  });
  await service.waitForIdle();

  const project = service.getProject(first.project.id);
  assert.equal(project.currentBuildId, first.build.id);
  assert.equal(project.latestBuildId, second.build.id);
  assert.equal(service.getBuild(first.build.id).status, "succeeded");
  assert.equal(service.getBuild(second.build.id).status, "failed");
  assert.equal(service.getBuild(second.build.id).stage, "export");
  assert.equal(service.getBuild(second.build.id).error?.code, "EXPORT_FAILED");
  await assert.rejects(
    readFile(join(root, "data", "releases", project.id, second.build.id, "index.html")),
    { code: "ENOENT" },
  );
});

test("reports validation and artifact verification failures without a release", async (t) => {
  const root = await tempDirectory(t);
  const exporter = new FakeGodotExporter();
  const service = new GodotBuildService({ dataDir: join(root, "data"), exporter });
  await service.init();
  const invalidArchive = join(root, "incoming", "invalid.zip");
  await createZip(invalidArchive, { "README.txt": "not a Godot project" });
  const invalid = await service.enqueueArchive({
    temporaryArchivePath: invalidArchive,
    originalFilename: "invalid.zip",
  });
  await service.waitForIdle();
  assert.equal(service.getBuild(invalid.build.id).error?.code, "PROJECT_NOT_FOUND");
  assert.equal(service.getCurrentRelease(invalid.project.id), null);

  exporter.handler = async (context) => {
    await mkdir(context.outputDir, { recursive: true });
    await writeFile(join(context.outputDir, "index.html"), "incomplete");
  };
  const incomplete = await service.enqueueArchive({
    temporaryArchivePath: await archiveAt(root, "incomplete.zip"),
    originalFilename: "incomplete.zip",
    projectId: invalid.project.id,
  });
  await service.waitForIdle();
  assert.equal(service.getBuild(incomplete.build.id).error?.code, "EXPORT_INCOMPLETE");
  assert.equal(service.getBuild(incomplete.build.id).stage, "verify");
  assert.equal(service.getCurrentRelease(invalid.project.id), null);
});
