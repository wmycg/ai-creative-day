import assert from "node:assert/strict";
import { mkdir, readFile, rm, writeFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import {
  compressWebPackage,
  inspectGodotWebPackage,
  verifyGodotWebPackage,
} from "@ai-creative-day/engine-sdk";
import { tempDirectory, writeGodotWebPackage } from "./helpers.js";

test("inspects a nested Godot Web package and creates compressed assets", async (t) => {
  const root = await tempDirectory(t);
  const packageRoot = join(root, "upload", "Game");
  await writeGodotWebPackage(packageRoot, "SDK Demo");
  const inspection = await inspectGodotWebPackage(join(root, "upload"));
  assert.equal(inspection.packageRoot, packageRoot);
  assert.equal(inspection.entrypoint, "index.html");
  assert.equal(inspection.title, "SDK Demo");
  await verifyGodotWebPackage(packageRoot);
  await compressWebPackage(packageRoot);
  assert.equal((await readFile(join(packageRoot, "index.wasm.gz"))).length > 0, true);
  await assert.rejects(readFile(join(packageRoot, "assets", "index.wasm.gz")), { code: "ENOENT" });
});

test("rejects an original Godot project with migration instructions", async (t) => {
  const root = await tempDirectory(t);
  await writeFile(join(root, "project.godot"), "config_version=5");
  await assert.rejects(
    inspectGodotWebPackage(root),
    (error: { code?: string; message?: string }) =>
      error.code === "SOURCE_PROJECT_NOT_SUPPORTED" && /导出 Web 游戏包/.test(error.message ?? ""),
  );
});

test("rejects missing required files", async (t) => {
  const root = await tempDirectory(t);
  await writeGodotWebPackage(root);
  await rm(join(root, "index.pck"));
  await assert.rejects(
    inspectGodotWebPackage(root),
    (error: { code?: string; stage?: string }) =>
      error.code === "INVALID_GODOT_WEB_PACKAGE" && error.stage === "validation",
  );
});

test("rejects an invalid WebAssembly binary", async (t) => {
  const root = await tempDirectory(t);
  await writeGodotWebPackage(root);
  await writeFile(join(root, "index.wasm"), "not wasm");
  await assert.rejects(
    verifyGodotWebPackage(root),
    (error: { code?: string }) => error.code === "INVALID_WASM_BINARY",
  );
});

test("rejects multiple Web package roots", async (t) => {
  const root = await tempDirectory(t);
  await writeGodotWebPackage(join(root, "One"));
  await writeGodotWebPackage(join(root, "Two"));
  await mkdir(join(root, "empty"));
  await assert.rejects(
    inspectGodotWebPackage(root),
    (error: { code?: string }) => error.code === "MULTIPLE_WEB_PACKAGES",
  );
});
