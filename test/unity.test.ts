import assert from "node:assert/strict";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { UnityWebBuilder, verifyUnityWebArtifacts } from "../src/unity/builder.js";
import { SUPPORTED_UNITY_VERSION, UnityProjectInspector } from "../src/unity/project.js";
import type { CommandResult } from "../src/godot/exporter.js";
import { tempDirectory } from "./helpers.js";

async function makeUnityProject(root: string, version = "6000.3.0f1"): Promise<string> {
  const project = join(root, "Game");
  await mkdir(join(project, "Assets", "Scenes"), { recursive: true });
  await mkdir(join(project, "ProjectSettings"), { recursive: true });
  await writeFile(join(project, "ProjectSettings", "ProjectVersion.txt"), `m_EditorVersion: ${version}\n`);
  await writeFile(join(project, "ProjectSettings", "ProjectSettings.asset"), "  productName: Unity Demo\n");
  await writeFile(join(project, "Assets", "Scenes", "Main.unity"), "scene");
  return project;
}

async function writeUnityArtifacts(output: string): Promise<void> {
  await mkdir(join(output, "Build"), { recursive: true });
  await Promise.all([
    writeFile(join(output, "index.html"), "<canvas id=\"unity-canvas\"></canvas>"),
    writeFile(join(output, "Build", "game.wasm"), "wasm"),
    writeFile(join(output, "Build", "game.data"), "data"),
    writeFile(join(output, "Build", "game.loader.js"), "loader"),
    writeFile(join(output, "Build", "game.framework.js"), "framework"),
  ]);
}

test("validates Unity 6.3 and reads the product name", async (t) => {
  const root = await tempDirectory(t);
  await makeUnityProject(root);
  const result = await new UnityProjectInspector().inspect(root);
  assert.equal(result.name, "Unity Demo");
  assert.equal(result.projectRoot, join(root, "Game"));

  const mismatchRoot = await tempDirectory(t);
  await makeUnityProject(mismatchRoot, "6000.2.8f1");
  await assert.rejects(
    new UnityProjectInspector().inspect(mismatchRoot),
    (error: { code?: string }) => error.code === "ENGINE_VERSION_MISMATCH",
  );
});

test("runs Unity batch BuildPipeline with enabled scenes and server compression", async (t) => {
  const root = await tempDirectory(t);
  const project = await makeUnityProject(root);
  const output = join(root, "output");
  const logFile = join(root, "build.log");
  let receivedArgs: string[] = [];
  const result: CommandResult = { code: 0, signal: null, stdout: "", stderr: "", timedOut: false };
  const builder = new UnityWebBuilder({
    enginePath: "UnityTest",
    commandRunner: async (_command, args, options) => {
      receivedArgs = args;
      assert.equal(options.env?.PLATFORM_WEB_BUILD_OUTPUT, output);
      await writeFile(join(root, "build.log.unity"), "Unity engine log\n");
      await writeUnityArtifacts(options.env!.PLATFORM_WEB_BUILD_OUTPUT!);
      return result;
    },
  });
  const build = await builder.build({
    projectDir: project,
    engineVersion: SUPPORTED_UNITY_VERSION,
    outputDir: output,
    logFile,
    timeoutMs: 1_000,
    onLog: () => {},
  });
  assert.equal(build.runtime, "web");
  assert.ok(receivedArgs.includes("-batchmode"));
  assert.ok(receivedArgs.includes("PlatformWebBuild.Build"));
  assert.ok(receivedArgs.includes("WebGL"));
  const script = await readFile(join(project, "Assets", "PlatformBuild", "Editor", "PlatformWebBuild.cs"), "utf8");
  assert.match(script, /EditorBuildSettings\.scenes/);
  assert.match(script, /BuildPipeline\.BuildPlayer/);
  assert.match(script, /WebGLCompressionFormat\.Disabled/);
  await verifyUnityWebArtifacts(output);
});

test("surfaces Unity failures and incomplete Web output", async (t) => {
  const root = await tempDirectory(t);
  const project = await makeUnityProject(root);
  const builder = new UnityWebBuilder({
    commandRunner: async () => ({
      code: 1,
      signal: null,
      stdout: "",
      stderr: "missing Android module",
      timedOut: false,
    }),
  });
  await assert.rejects(
    builder.build({
      projectDir: project,
      engineVersion: SUPPORTED_UNITY_VERSION,
      outputDir: join(root, "failed-output"),
      logFile: join(root, "failed.log"),
      timeoutMs: 1_000,
      onLog: () => {},
    }),
    (error: { code?: string; message?: string }) =>
      error.code === "UNITY_BUILD_FAILED" && Boolean(error.message?.includes("missing Android module")),
  );
  await mkdir(join(root, "incomplete"));
  await writeFile(join(root, "incomplete", "index.html"), "html");
  await assert.rejects(
    verifyUnityWebArtifacts(join(root, "incomplete")),
    (error: { code?: string }) => error.code === "UNITY_EXPORT_INCOMPLETE",
  );
});
