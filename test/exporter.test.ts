import assert from "node:assert/strict";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import {
  GodotWebExporter,
  verifyWebArtifacts,
  type CommandResult,
} from "../src/godot/exporter.js";
import { SUPPORTED_GODOT_VERSION } from "../src/godot/types.js";
import { tempDirectory, writeSuccessfulArtifacts } from "./helpers.js";

const versionResult: CommandResult = {
  code: 0,
  signal: null,
  stdout: "4.7.2.stable.official.test\n",
  stderr: "",
  timedOut: false,
};

function context(projectDir: string, outputDir: string, logFile: string) {
  return {
    projectDir,
    outputDir,
    logFile,
    engineVersion: SUPPORTED_GODOT_VERSION,
    timeoutMs: 1_000,
    onLog: () => {},
  };
}

test("runs Godot 4.7.2 headless Web export with single-threaded settings", async (t) => {
  const root = await tempDirectory(t);
  const projectDir = join(root, "project");
  const templatesDir = join(root, "templates");
  const outputDir = join(root, "output");
  await mkdir(projectDir, { recursive: true });
  await mkdir(templatesDir, { recursive: true });
  let exportArgs: string[] = [];
  const exporter = new GodotWebExporter({
    enginePath: "godot-test",
    templatesDir,
    commandRunner: async (_command, args, options) => {
      if (args[0] === "--version") return versionResult;
      exportArgs = args;
      await writeSuccessfulArtifacts(context(projectDir, outputDir, join(root, "build.log")));
      options.onOutput("export complete\n");
      return { ...versionResult, stdout: "export complete\n" };
    },
  });

  const result = await exporter.build(context(projectDir, outputDir, join(root, "build.log")));
  assert.equal(result.entrypoint, "index.html");
  assert.equal(result.runtime, "web");
  assert.deepEqual(exportArgs.slice(0, 3), ["--headless", "--path", projectDir]);
  assert.deepEqual(exportArgs.slice(3, 5), ["--export-release", "Web"]);
  assert.equal(exportArgs[5], join(outputDir, "index.html"));
  assert.match(await readFile(join(projectDir, "export_presets.cfg"), "utf8"), /thread_support=false/);
  await verifyWebArtifacts(result.artifactDir);
});

test("reports missing templates and mismatched engine versions", async (t) => {
  const root = await tempDirectory(t);
  const projectDir = join(root, "project");
  await mkdir(projectDir);
  const missing = new GodotWebExporter({ templatesDir: join(root, "missing") });
  await assert.rejects(
    missing.build(context(projectDir, join(root, "out"), join(root, "missing.log"))),
    (error: { code?: string; stage?: string }) =>
      error.code === "EXPORT_TEMPLATES_MISSING" && error.stage === "engine",
  );

  const templatesDir = join(root, "templates");
  await mkdir(templatesDir);
  const mismatch = new GodotWebExporter({
    templatesDir,
    commandRunner: async () => ({ ...versionResult, stdout: "4.6.1.stable.official\n" }),
  });
  await assert.rejects(
    mismatch.build(context(projectDir, join(root, "out2"), join(root, "mismatch.log"))),
    (error: { code?: string }) => error.code === "ENGINE_VERSION_MISMATCH",
  );
});

test("surfaces export exit codes and rejects incomplete artifacts", async (t) => {
  const root = await tempDirectory(t);
  const projectDir = join(root, "project");
  const templatesDir = join(root, "templates");
  await mkdir(projectDir);
  await mkdir(templatesDir);
  const exporter = new GodotWebExporter({
    templatesDir,
    commandRunner: async (_command, args) => {
      if (args[0] === "--version") return versionResult;
      return { ...versionResult, code: 1, stdout: "", stderr: "Missing dependency" };
    },
  });
  await assert.rejects(
    exporter.build(context(projectDir, join(root, "out"), join(root, "failed.log"))),
    (error: { code?: string; message?: string }) =>
      error.code === "EXPORT_FAILED" && Boolean(error.message?.includes("Missing dependency")),
  );

  const incomplete = join(root, "incomplete");
  await mkdir(incomplete);
  await writeFile(join(incomplete, "index.html"), "html");
  await assert.rejects(
    verifyWebArtifacts(incomplete),
    (error: { code?: string; stage?: string }) =>
      error.code === "EXPORT_INCOMPLETE" && error.stage === "verify",
  );
});
