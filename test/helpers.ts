import { createWriteStream } from "node:fs";
import { mkdir, mkdtemp, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { pipeline } from "node:stream/promises";
import { ZipFile } from "yazl";

export const VALID_PROJECT = `; Engine configuration file.
config_version=5

[application]
config/name="Source Project"
config/features=PackedStringArray("4.7", "GL Compatibility")
`;

export function godotWebEntries(prefix = "Game", title = "Test Game"): Record<string, string | Buffer> {
  const path = (file: string) => prefix ? `${prefix}/${file}` : file;
  return {
    [path("index.html")]: `<html><head><title>${title}</title></head><body><canvas id="canvas"></canvas><script src="index.js"></script></body></html>`,
    [path("index.js")]: "console.log('godot');",
    [path("index.wasm")]: Buffer.from([0, 97, 115, 109, 1, 0, 0, 0]),
    [path("index.pck")]: "test pack",
  };
}

export async function writeGodotWebPackage(directory: string, title = "Test Game"): Promise<void> {
  await mkdir(directory, { recursive: true });
  await Promise.all(Object.entries(godotWebEntries("", title)).map(([file, contents]) =>
    writeFile(join(directory, file), contents),
  ));
}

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
