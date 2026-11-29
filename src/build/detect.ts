import yauzl, { type ZipFile } from "yauzl";
import { EngineBuildError, GODOT_WEB_REQUIRED_FILES, type EngineKind } from "@ai-creative-day/engine-sdk";

function openArchive(path: string): Promise<ZipFile> {
  return new Promise((resolve, reject) => {
    yauzl.open(path, { lazyEntries: true, autoClose: true }, (error, archive) => {
      if (error || !archive) reject(error ?? new Error("无法读取 ZIP"));
      else resolve(archive);
    });
  });
}

export async function detectArchiveEngine(archivePath: string): Promise<EngineKind> {
  let archive: ZipFile;
  try {
    archive = await openArchive(archivePath);
  } catch (error) {
    throw new EngineBuildError("INVALID_ARCHIVE", "ZIP 归档无效或已损坏", "validation", {
      cause: error,
    });
  }

  return new Promise<EngineKind>((resolve, reject) => {
    const engines = new Set<EngineKind>();
    const godotWebFiles = new Set<string>();
    let entries = 0;
    let settled = false;
    const fail = (cause: unknown) => {
      if (settled) return;
      settled = true;
      archive.close();
      reject(
        new EngineBuildError(
          "INVALID_ARCHIVE",
          `无法识别工程归档: ${cause instanceof Error ? cause.message : String(cause)}`,
          "validation",
          { cause },
        ),
      );
    };

    archive.once("error", fail);
    archive.once("end", () => {
      if (settled) return;
      settled = true;
      if (GODOT_WEB_REQUIRED_FILES.every((file) => godotWebFiles.has(file))) engines.add("godot");
      if (engines.size !== 1) {
        reject(
          new EngineBuildError(
            engines.size === 0 ? "ENGINE_NOT_DETECTED" : "AMBIGUOUS_ENGINE",
            engines.size === 0
              ? "未找到 Unity/Unreal 原工程标识或完整的 Godot Web 游戏包"
              : "归档中同时包含多种引擎标识，请只上传一个游戏包或原工程",
            "validation",
          ),
        );
        return;
      }
      resolve([...engines][0]);
    });
    archive.on("entry", (entry) => {
      if (settled) return;
      entries += 1;
      if (entries > 30_000) {
        fail(new Error("归档文件数量超过识别上限"));
        return;
      }
      const name = entry.fileName;
      if (name.endsWith(".uproject")) engines.add("unreal");
      if (name === "ProjectSettings/ProjectVersion.txt" || name.endsWith("/ProjectSettings/ProjectVersion.txt")) {
        engines.add("unity");
      }
      if (name === "project.godot" || name.endsWith("/project.godot")) engines.add("godot");
      const basename = name.split("/").pop();
      if (basename && (GODOT_WEB_REQUIRED_FILES as readonly string[]).includes(basename)) {
        godotWebFiles.add(basename);
      }
      archive.readEntry();
    });
    archive.readEntry();
  });
}
