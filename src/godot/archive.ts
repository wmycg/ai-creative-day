import { createWriteStream } from "node:fs";
import { mkdir } from "node:fs/promises";
import { dirname, resolve, sep } from "node:path";
import { pipeline } from "node:stream/promises";
import yauzl, { type Entry, type ZipFile } from "yauzl";
import { GodotBuildError } from "./types.js";

export interface ArchiveLimits {
  maxEntries: number;
  maxExtractedBytes: number;
}

function openArchive(filePath: string): Promise<ZipFile> {
  return new Promise((resolveOpen, reject) => {
    yauzl.open(
      filePath,
      { lazyEntries: true, autoClose: true, validateEntrySizes: true },
      (error, zipFile) => {
        if (error || !zipFile) {
          reject(error ?? new Error("无法打开 ZIP 归档"));
          return;
        }
        resolveOpen(zipFile);
      },
    );
  });
}

function entryTarget(destination: string, entry: Entry): string {
  const name = entry.fileName;
  if (
    !name ||
    name.includes("\0") ||
    name.includes("\\") ||
    name.startsWith("/") ||
    /^[a-zA-Z]:/.test(name)
  ) {
    throw new Error(`归档包含非法路径: ${name || "<empty>"}`);
  }

  const segments = name.split("/");
  if (segments.some((segment) => segment === "..")) {
    throw new Error(`归档包含越界路径: ${name}`);
  }

  const unixMode = (entry.externalFileAttributes >>> 16) & 0xffff;
  if ((unixMode & 0o170000) === 0o120000) {
    throw new Error(`归档包含不支持的符号链接: ${name}`);
  }

  const root = resolve(destination);
  const target = resolve(root, ...segments);
  if (target !== root && !target.startsWith(`${root}${sep}`)) {
    throw new Error(`归档路径超出工程目录: ${name}`);
  }
  return target;
}

export async function extractProjectArchive(
  archivePath: string,
  destination: string,
  limits: ArchiveLimits,
): Promise<void> {
  await mkdir(destination, { recursive: true });
  let zipFile: ZipFile;
  try {
    zipFile = await openArchive(archivePath);
  } catch (error) {
    throw new GodotBuildError("INVALID_ARCHIVE", "ZIP 归档无效或已损坏", "validation", {
      cause: error,
    });
  }

  await new Promise<void>((resolveExtract, reject) => {
    let settled = false;
    let entryCount = 0;
    let extractedBytes = 0;

    const fail = (cause: unknown) => {
      if (settled) return;
      settled = true;
      zipFile.close();
      const message = cause instanceof Error ? cause.message : String(cause);
      reject(
        new GodotBuildError("INVALID_ARCHIVE", `无法安全解压工程: ${message}`, "validation", {
          cause,
        }),
      );
    };

    zipFile.once("error", fail);
    zipFile.once("end", () => {
      if (settled) return;
      settled = true;
      resolveExtract();
    });

    zipFile.on("entry", (entry: Entry) => {
      if (settled) return;
      try {
        entryCount += 1;
        extractedBytes += entry.uncompressedSize;
        if (entryCount > limits.maxEntries) {
          throw new Error(`文件数量超过上限 ${limits.maxEntries}`);
        }
        if (extractedBytes > limits.maxExtractedBytes) {
          throw new Error(`解压后大小超过上限 ${limits.maxExtractedBytes} 字节`);
        }
      } catch (error) {
        fail(error);
        return;
      }

      let target: string;
      try {
        target = entryTarget(destination, entry);
      } catch (error) {
        fail(error);
        return;
      }

      if (entry.fileName.endsWith("/")) {
        mkdir(target, { recursive: true }).then(() => {
          if (!settled) zipFile.readEntry();
        }, fail);
        return;
      }

      zipFile.openReadStream(entry, (openError, readStream) => {
        if (openError || !readStream) {
          fail(openError ?? new Error(`无法读取归档条目: ${entry.fileName}`));
          return;
        }

        mkdir(dirname(target), { recursive: true })
          .then(() => pipeline(readStream, createWriteStream(target, { flags: "wx" })))
          .then(() => {
            if (!settled) zipFile.readEntry();
          }, fail);
      });
    });

    zipFile.readEntry();
  });
}
