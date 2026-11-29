import { createReadStream, createWriteStream } from "node:fs";
import { readFile, readdir, stat } from "node:fs/promises";
import { join, relative } from "node:path";
import { pipeline } from "node:stream/promises";
import { constants, createGzip } from "node:zlib";

export const GODOT_WEB_REQUIRED_FILES = ["index.html", "index.js", "index.wasm", "index.pck"] as const;

export interface GodotWebPackageInspection {
  packageRoot: string;
  entrypoint: "index.html";
  title?: string;
}

export class GodotWebPackageError extends Error {
  constructor(
    public readonly code: string,
    message: string,
    public readonly stage: "validation" | "verify" = "validation",
    options?: ErrorOptions,
  ) {
    super(message, options);
    this.name = "GodotWebPackageError";
  }
}

async function listFiles(root: string): Promise<string[]> {
  const files: string[] = [];
  const pending = [root];
  while (pending.length > 0) {
    const directory = pending.pop()!;
    for (const entry of await readdir(directory, { withFileTypes: true })) {
      const absolute = join(directory, entry.name);
      if (entry.isDirectory()) pending.push(absolute);
      else if (entry.isFile()) files.push(relative(root, absolute).replaceAll("\\", "/"));
    }
  }
  return files;
}

export async function verifyGodotWebPackage(packageRoot: string): Promise<void> {
  for (const file of GODOT_WEB_REQUIRED_FILES) {
    let valid = false;
    try {
      const fileStat = await stat(join(packageRoot, file));
      valid = fileStat.isFile() && fileStat.size > 0;
    } catch {
      // A stable validation error is more useful than a filesystem-specific error.
    }
    if (!valid) {
      throw new GodotWebPackageError(
        "INVALID_GODOT_WEB_PACKAGE",
        `Godot Web 游戏包缺少有效文件: ${file}`,
      );
    }
  }

  const html = await readFile(join(packageRoot, "index.html"), "utf8");
  if (!html.includes("index.js")) {
    throw new GodotWebPackageError(
      "INVALID_GODOT_WEB_PACKAGE",
      "index.html 未引用 index.js，不是有效的 Godot Web 入口",
    );
  }
  const wasm = await readFile(join(packageRoot, "index.wasm"));
  if (!wasm.subarray(0, 4).equals(Buffer.from([0, 97, 115, 109]))) {
    throw new GodotWebPackageError("INVALID_WASM_BINARY", "index.wasm 不是有效的 WebAssembly 文件");
  }
}

export async function inspectGodotWebPackage(extractedRoot: string): Promise<GodotWebPackageInspection> {
  const files = await listFiles(extractedRoot);
  if (files.some((file) => file === "project.godot" || file.endsWith("/project.godot"))) {
    throw new GodotWebPackageError(
      "SOURCE_PROJECT_NOT_SUPPORTED",
      "上传的是 Godot 原工程。请先在开发者机器导出 Web 游戏包，再上传包含 index.html、index.js、index.wasm 和 index.pck 的 ZIP",
    );
  }

  const htmlEntries = files.filter((file) => file === "index.html" || file.endsWith("/index.html"));
  if (htmlEntries.length !== 1) {
    throw new GodotWebPackageError(
      htmlEntries.length === 0 ? "INVALID_GODOT_WEB_PACKAGE" : "MULTIPLE_WEB_PACKAGES",
      htmlEntries.length === 0 ? "ZIP 中没有找到 Godot Web 入口 index.html" : "ZIP 中包含多个 Web 游戏包",
    );
  }
  const htmlEntry = htmlEntries[0];
  const rootParts = htmlEntry.split("/").slice(0, -1);
  const packageRoot = join(extractedRoot, ...rootParts);
  await verifyGodotWebPackage(packageRoot);
  const html = await readFile(join(packageRoot, "index.html"), "utf8");
  const title = /<title>([^<]+)<\/title>/i.exec(html)?.[1]?.trim();
  return { packageRoot, entrypoint: "index.html", title: title || undefined };
}

export async function compressWebPackage(packageRoot: string): Promise<void> {
  const compressibleExtension = /\.(?:html|js|json|pck|svg|wasm)$/;
  for (const entry of await readdir(packageRoot, { withFileTypes: true })) {
    const path = join(packageRoot, entry.name);
    if (entry.isDirectory()) {
      await compressWebPackage(path);
      continue;
    }
    if (!entry.isFile() || !compressibleExtension.test(entry.name)) continue;
    await pipeline(
      createReadStream(path),
      createGzip({ level: constants.Z_BEST_COMPRESSION }),
      createWriteStream(`${path}.gz`, { flags: "wx" }),
    );
  }
}
