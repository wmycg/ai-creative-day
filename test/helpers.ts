import { createWriteStream } from "node:fs";
import { mkdir, mkdtemp, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { pipeline } from "node:stream/promises";
import { ZipFile } from "yazl";
import type { GodotBuildAdapter, GodotBuildContext, GodotBuildResult } from "../src/godot/types.js";

export const VALID_PROJECT = `; Engine configuration file.
config_version=5

[application]

config/name="Test Game"
config/features=PackedStringArray("4.7", "GL Compatibility")
run/main_scene="res://Main.tscn"

[rendering]

renderer/rendering_method="gl_compatibility"
renderer/rendering_method.mobile="gl_compatibility"
`;

export async function tempDirectory(t: { after: (hook: () => Promise<void>) => void }): Promise<string> {
  const directory = await mkdtemp(join(tmpdir(), "godot-web-test-"));
  t.after(async () => {
    const { rm } = await import("node:fs/promises");
    await rm(directory, { recursive: true, force: true });
  });
  return directory;
}

export async function createZip(path: string, entries: Record<string, string | Buffer>): Promise<void> {
  await mkdir(dirname(path), { recursive: true });
  const zip = new ZipFile();
  for (const [name, contents] of Object.entries(entries)) {
    zip.addBuffer(Buffer.isBuffer(contents) ? contents : Buffer.from(contents), name);
  }
  const writing = pipeline(zip.outputStream, createWriteStream(path));
  zip.end();
  await writing;
}

export async function writeSuccessfulArtifacts(context: GodotBuildContext): Promise<void> {
  await mkdir(context.outputDir, { recursive: true });
  await Promise.all([
    writeFile(join(context.outputDir, "index.html"), '<html><body><canvas id="canvas"></canvas><script src="index.js"></script></body></html>'),
    writeFile(join(context.outputDir, "index.js"), "console.log('godot');"),
    writeFile(join(context.outputDir, "index.wasm"), Buffer.from([0, 97, 115, 109, 1, 0, 0, 0])),
    writeFile(join(context.outputDir, "index.pck"), "test pack"),
  ]);
}

export class FakeGodotExporter implements GodotBuildAdapter {
  readonly contexts: GodotBuildContext[] = [];
  handler?: (context: GodotBuildContext, invocation: number) => Promise<void>;

  async build(context: GodotBuildContext): Promise<GodotBuildResult> {
    this.contexts.push(context);
    if (this.handler) await this.handler(context, this.contexts.length);
    else await writeSuccessfulArtifacts(context);
    return {
      artifactDir: context.outputDir,
      entrypoint: "index.html",
      runtime: "web",
      logFile: context.logFile,
    };
  }
}
