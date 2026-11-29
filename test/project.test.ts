import assert from "node:assert/strict";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { configureSingleThreadWebExport, inspectGodotProject } from "../src/godot/project.js";
import { VALID_PROJECT, tempDirectory } from "./helpers.js";

async function projectAt(root: string, contents = VALID_PROJECT): Promise<void> {
  await mkdir(join(root, "Game"), { recursive: true });
  await writeFile(join(root, "Game", "project.godot"), contents);
}

test("inspects the project root, version and Compatibility renderer", async (t) => {
  const root = await tempDirectory(t);
  await projectAt(root);
  const result = await inspectGodotProject(root);
  assert.equal(result.projectRoot, join(root, "Game"));
  assert.equal(result.name, "Test Game");
  assert.equal(result.versionFeature, "4.7");
});

test("rejects an engine version mismatch", async (t) => {
  const root = await tempDirectory(t);
  await projectAt(root, VALID_PROJECT.replace('"4.7"', '"4.6"'));
  await assert.rejects(
    inspectGodotProject(root),
    (error: { code?: string; stage?: string }) =>
      error.code === "ENGINE_VERSION_MISMATCH" && error.stage === "validation",
  );
});

test("rejects non-Compatibility rendering and C# projects", async (t) => {
  const forwardRoot = await tempDirectory(t);
  await projectAt(forwardRoot, VALID_PROJECT.replaceAll("gl_compatibility", "forward_plus"));
  await assert.rejects(
    inspectGodotProject(forwardRoot),
    (error: { code?: string }) => error.code === "UNSUPPORTED_RENDERER",
  );

  const csharpRoot = await tempDirectory(t);
  await projectAt(csharpRoot);
  await writeFile(join(csharpRoot, "Game", "Player.cs"), "public class Player {}");
  await assert.rejects(
    inspectGodotProject(csharpRoot),
    (error: { code?: string }) => error.code === "UNSUPPORTED_CSHARP",
  );
});

test("rejects missing, duplicate and native-extension projects", async (t) => {
  const missingRoot = await tempDirectory(t);
  await assert.rejects(
    inspectGodotProject(missingRoot),
    (error: { code?: string }) => error.code === "PROJECT_NOT_FOUND",
  );

  const duplicateRoot = await tempDirectory(t);
  await projectAt(duplicateRoot);
  await mkdir(join(duplicateRoot, "Other"));
  await writeFile(join(duplicateRoot, "Other", "project.godot"), VALID_PROJECT);
  await assert.rejects(
    inspectGodotProject(duplicateRoot),
    (error: { code?: string }) => error.code === "MULTIPLE_PROJECTS",
  );

  const extensionRoot = await tempDirectory(t);
  await projectAt(extensionRoot);
  await writeFile(join(extensionRoot, "Game", "native.gdextension"), "[configuration]");
  await assert.rejects(
    inspectGodotProject(extensionRoot),
    (error: { code?: string }) => error.code === "UNSUPPORTED_GDEXTENSION",
  );
});

test("generates a single-threaded Web export preset in the build copy", async (t) => {
  const root = await tempDirectory(t);
  await projectAt(root);
  await writeFile(join(root, "Game", "export_presets.cfg"), "old presets");
  await configureSingleThreadWebExport(join(root, "Game"));
  const preset = await readFile(join(root, "Game", "export_presets.cfg"), "utf8");
  assert.match(preset, /platform="Web"/);
  assert.match(preset, /variant\/thread_support=false/);
  assert.match(preset, /variant\/extensions_support=false/);
  assert.doesNotMatch(preset, /old presets/);
});
