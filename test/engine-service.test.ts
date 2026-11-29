import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { EngineBuildService } from "../src/build/service.js";
import { EngineBuildError, type EngineBuildAdapter } from "@ai-creative-day/engine-sdk";
import { verifyUnityWebArtifacts } from "../src/unity/builder.js";
import { SUPPORTED_UNITY_VERSION, UnityProjectInspector } from "../src/unity/project.js";
import { verifyUnrealWin64Artifacts } from "../src/unreal/builder.js";
import { SUPPORTED_UNREAL_VERSION, UnrealProjectInspector } from "../src/unreal/project.js";
import { createZip, tempDirectory } from "./helpers.js";

async function unityArchive(path: string): Promise<string> {
  await createZip(path, {
    "Game/ProjectSettings/ProjectVersion.txt": "m_EditorVersion: 6000.3.0f1",
    "Game/ProjectSettings/ProjectSettings.asset": "productName: Demo",
    "Game/Assets/Main.unity": "scene",
  });
  return path;
}

async function unrealArchive(path: string): Promise<string> {
  await createZip(path, {
    "Demo/Demo.uproject": JSON.stringify({ EngineAssociation: "5.8" }),
    "Demo/Config/DefaultEngine.ini": "[/Script/EngineSettings.GameMapsSettings]",
  });
  return path;
}

test("shared build service preserves a Unity release after a failed update", async (t) => {
  const root = await tempDirectory(t);
  let invocation = 0;
  const adapter: EngineBuildAdapter = {
    build: async (context) => {
      invocation += 1;
      if (invocation === 2) throw new EngineBuildError("UNITY_BUILD_FAILED", "dependency missing", "export");
      await mkdir(join(context.outputDir, "Build"), { recursive: true });
      await Promise.all([
        writeFile(join(context.outputDir, "index.html"), "unity"),
        writeFile(join(context.outputDir, "Build", "game.wasm"), "wasm"),
        writeFile(join(context.outputDir, "Build", "game.data"), "data"),
        writeFile(join(context.outputDir, "Build", "game.loader.js"), "loader"),
        writeFile(join(context.outputDir, "Build", "game.framework.js"), "framework"),
      ]);
      return { artifactDir: context.outputDir, entrypoint: "index.html", runtime: "web", logFile: context.logFile };
    },
  };
  const service = new EngineBuildService({
    engine: "unity",
    engineVersion: SUPPORTED_UNITY_VERSION,
    dataDir: join(root, "data"),
    adapter,
    inspector: new UnityProjectInspector(),
    verifyArtifacts: verifyUnityWebArtifacts,
  });
  await service.init();
  const first = await service.enqueueArchive({
    temporaryArchivePath: await unityArchive(join(root, "v1.zip")),
    originalFilename: "v1.zip",
  });
  await service.waitForIdle();
  const second = await service.enqueueArchive({
    temporaryArchivePath: await unityArchive(join(root, "v2.zip")),
    originalFilename: "v2.zip",
    projectId: first.project.id,
  });
  await service.waitForIdle();
  assert.equal(service.getBuild(first.build.id).status, "succeeded");
  assert.equal(service.getBuild(second.build.id).status, "failed");
  assert.equal(service.getProject(first.project.id).currentBuildId, first.build.id);
  assert.equal(service.getProject(first.project.id).latestBuildId, second.build.id);
});

test("an Unreal startup failure prevents release promotion", async (t) => {
  const root = await tempDirectory(t);
  const adapter: EngineBuildAdapter = {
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
  const service = new EngineBuildService({
    engine: "unreal",
    engineVersion: SUPPORTED_UNREAL_VERSION,
    dataDir: join(root, "data"),
    adapter,
    inspector: new UnrealProjectInspector(),
    verifyArtifacts: (artifactDir, result) => verifyUnrealWin64Artifacts(artifactDir, result.entrypoint),
    startupCheck: async () => {
      throw new EngineBuildError("STARTUP_CHECK_FAILED", "streamer did not connect", "startup");
    },
  });
  await service.init();
  const { project, build } = await service.enqueueArchive({
    temporaryArchivePath: await unrealArchive(join(root, "game.zip")),
    originalFilename: "game.zip",
  });
  await service.waitForIdle();
  const failed = service.getBuild(build.id);
  assert.equal(failed.status, "failed");
  assert.equal(failed.stage, "startup");
  assert.equal(failed.error?.code, "STARTUP_CHECK_FAILED");
  assert.equal(service.getProject(project.id).currentBuildId, null);
  assert.equal(service.getCurrentRelease(project.id), null);
});
