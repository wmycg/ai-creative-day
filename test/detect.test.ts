import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { detectArchiveEngine } from "../src/build/detect.js";
import { createZip, godotWebEntries, tempDirectory, VALID_PROJECT } from "./helpers.js";

test("detects Godot Web packages and Unity/Unreal original projects", async (t) => {
  const root = await tempDirectory(t);
  const cases = [
    { engine: "godot", entries: godotWebEntries() },
    {
      engine: "unity",
      entries: {
        "Game/ProjectSettings/ProjectVersion.txt": "m_EditorVersion: 6000.3.0f1",
        "Game/Assets/Main.unity": "scene",
      },
    },
    {
      engine: "unreal",
      entries: { "Game/Demo.uproject": '{"EngineAssociation":"5.8"}' },
    },
  ];
  for (const item of cases) {
    const archive = join(root, `${item.engine}.zip`);
    await createZip(archive, item.entries);
    assert.equal(await detectArchiveEngine(archive), item.engine);
  }
});

test("rejects unknown, ambiguous and corrupt archives", async (t) => {
  const root = await tempDirectory(t);
  const unknown = join(root, "unknown.zip");
  await createZip(unknown, { "README.txt": "none" });
  await assert.rejects(
    detectArchiveEngine(unknown),
    (error: { code?: string; stage?: string }) =>
      error.code === "ENGINE_NOT_DETECTED" && error.stage === "validation",
  );

  const ambiguous = join(root, "ambiguous.zip");
  await createZip(ambiguous, {
    "Godot/project.godot": VALID_PROJECT,
    "Unity/ProjectSettings/ProjectVersion.txt": "m_EditorVersion: 6000.3.0f1",
  });
  await assert.rejects(
    detectArchiveEngine(ambiguous),
    (error: { code?: string }) => error.code === "AMBIGUOUS_ENGINE",
  );

  const corrupt = join(root, "corrupt.zip");
  await mkdir(root, { recursive: true });
  await writeFile(corrupt, "broken");
  await assert.rejects(
    detectArchiveEngine(corrupt),
    (error: { code?: string }) => error.code === "INVALID_ARCHIVE",
  );
});
