import assert from "node:assert/strict";
import { readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { extractProjectArchive } from "../src/godot/archive.js";
import { VALID_PROJECT, createZip, tempDirectory } from "./helpers.js";

const limits = { maxEntries: 100, maxExtractedBytes: 1024 * 1024 };

test("extracts a nested Godot project archive", async (t) => {
  const root = await tempDirectory(t);
  const archive = join(root, "project.zip");
  const destination = join(root, "out");
  await createZip(archive, {
    "Game/project.godot": VALID_PROJECT,
    "Game/Main.tscn": "[gd_scene format=3]",
    "Game/Main.gd": "extends Node",
  });

  await extractProjectArchive(archive, destination, limits);
  assert.match(await readFile(join(destination, "Game", "project.godot"), "utf8"), /Source Project/);
});

test("rejects path traversal entries without writing outside the workspace", async (t) => {
  const root = await tempDirectory(t);
  const archive = join(root, "project.zip");
  await createZip(archive, { "safe.txt": "safe" });
  const original = await readFile(archive);
  const malicious = Buffer.from(original);
  const safeName = Buffer.from("safe.txt");
  const traversalName = Buffer.from("../x.txt");
  assert.equal(safeName.length, traversalName.length);
  for (let offset = 0; offset < malicious.length; offset += 1) {
    if (malicious.subarray(offset, offset + safeName.length).equals(safeName)) {
      traversalName.copy(malicious, offset);
    }
  }
  await writeFile(archive, malicious);

  await assert.rejects(
    extractProjectArchive(archive, join(root, "out"), limits),
    (error: { code?: string }) => error.code === "INVALID_ARCHIVE",
  );
  await assert.rejects(readFile(join(root, "x.txt")), { code: "ENOENT" });
});

test("rejects a corrupt ZIP and enforces extraction limits", async (t) => {
  const root = await tempDirectory(t);
  const invalid = join(root, "invalid.zip");
  await writeFile(invalid, "not a zip");
  await assert.rejects(
    extractProjectArchive(invalid, join(root, "invalid-out"), limits),
    (error: { code?: string }) => error.code === "INVALID_ARCHIVE",
  );

  const valid = join(root, "valid.zip");
  await createZip(valid, { "a.txt": "a", "b.txt": "b" });
  await assert.rejects(
    extractProjectArchive(valid, join(root, "limited-out"), { ...limits, maxEntries: 1 }),
    (error: { code?: string }) => error.code === "INVALID_ARCHIVE",
  );
});
