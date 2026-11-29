import assert from "node:assert/strict";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { UnrealWin64Builder, verifyUnrealWin64Artifacts } from "../src/unreal/builder.js";
import {
  SUPPORTED_UNREAL_VERSION,
  UnrealProjectInspector,
  enablePixelStreaming2,
} from "../src/unreal/project.js";
import { tempDirectory } from "./helpers.js";

async function makeUnrealProject(root: string, association = "5.8"): Promise<string> {
  const project = join(root, "Demo");
  await mkdir(project, { recursive: true });
  await writeFile(join(project, "Demo.uproject"), JSON.stringify({
    FileVersion: 3,
    EngineAssociation: association,
    Plugins: [{ Name: "PixelStreaming2", Enabled: false }, { Name: "Other", Enabled: true }],
  }));
  return project;
}

test("validates Unreal 5.8 and enables Pixel Streaming 2 in the build copy", async (t) => {
  const root = await tempDirectory(t);
  await makeUnrealProject(root);
  const inspection = await new UnrealProjectInspector().inspect(root);
  assert.equal(inspection.name, "Demo");
  await enablePixelStreaming2(join(root, "Demo", "Demo.uproject"));
  const descriptor = JSON.parse(await readFile(join(root, "Demo", "Demo.uproject"), "utf8"));
  assert.equal(descriptor.Plugins.find((plugin: { Name: string }) => plugin.Name === "PixelStreaming2").Enabled, true);
  assert.equal(descriptor.Plugins.find((plugin: { Name: string }) => plugin.Name === "Other").Enabled, true);

  const mismatchRoot = await tempDirectory(t);
  await makeUnrealProject(mismatchRoot, "5.7");
  await assert.rejects(
    new UnrealProjectInspector().inspect(mismatchRoot),
    (error: { code?: string }) => error.code === "ENGINE_VERSION_MISMATCH",
  );
});

test("runs RunUAT BuildCookRun for Win64 and verifies the executable", async (t) => {
  const root = await tempDirectory(t);
  const project = await makeUnrealProject(root);
  const output = join(root, "package");
  let args: string[] = [];
  const builder = new UnrealWin64Builder({
    runUatPath: "RunUAT.bat",
    commandRunner: async (_command, receivedArgs) => {
      args = receivedArgs;
      const archiveArg = receivedArgs.find((argument) => argument.startsWith("-archivedirectory="));
      const archive = archiveArg!.slice("-archivedirectory=".length);
      await mkdir(join(archive, "Windows"), { recursive: true });
      await writeFile(join(archive, "Windows", "Demo.exe"), "executable");
      return { code: 0, signal: null, stdout: "Automation success", stderr: "", timedOut: false };
    },
  });
  const result = await builder.build({
    projectDir: project,
    engineVersion: SUPPORTED_UNREAL_VERSION,
    outputDir: output,
    logFile: join(root, "build.log"),
    timeoutMs: 1_000,
    onLog: () => {},
  });
  assert.ok(args.includes("BuildCookRun"));
  assert.ok(args.includes("-platform=Win64"));
  assert.ok(args.includes("-clientconfig=Shipping"));
  assert.ok(args.includes("-cook"));
  assert.equal(result.runtime, "win64-pixel-streaming");
  assert.equal(result.entrypoint, "Windows/Demo.exe");
  const descriptor = JSON.parse(await readFile(join(project, "Demo.uproject"), "utf8"));
  assert.equal(descriptor.Plugins.find((plugin: { Name: string }) => plugin.Name === "PixelStreaming2").Enabled, true);
  await verifyUnrealWin64Artifacts(output, result.entrypoint);
});

test("reports UAT dependency failures and missing packages", async (t) => {
  const root = await tempDirectory(t);
  const project = await makeUnrealProject(root);
  const builder = new UnrealWin64Builder({
    commandRunner: async () => ({
      code: 1,
      signal: null,
      stdout: "",
      stderr: "Visual Studio toolchain missing",
      timedOut: false,
    }),
  });
  await assert.rejects(
    builder.build({
      projectDir: project,
      engineVersion: SUPPORTED_UNREAL_VERSION,
      outputDir: join(root, "output"),
      logFile: join(root, "build.log"),
      timeoutMs: 1_000,
      onLog: () => {},
    }),
    (error: { code?: string; message?: string }) =>
      error.code === "UNREAL_BUILD_FAILED" && Boolean(error.message?.includes("Visual Studio")),
  );
  await assert.rejects(
    verifyUnrealWin64Artifacts(join(root, "missing"), "Windows/Demo.exe"),
    (error: { code?: string }) => error.code === "UNREAL_PACKAGE_INCOMPLETE",
  );
});
