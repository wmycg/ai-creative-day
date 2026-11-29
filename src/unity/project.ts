import { readFile, stat } from "node:fs/promises";
import { basename, join } from "node:path";
import { listProjectFiles } from "../build/files.js";
import {
  EngineBuildError,
  type EngineProjectInspection,
  type EngineProjectInspector,
} from "@ai-creative-day/engine-sdk";

export const SUPPORTED_UNITY_VERSION = "6.3";
export const SUPPORTED_UNITY_EDITOR_PREFIX = "6000.3";
const VERSION_FILE = "ProjectSettings/ProjectVersion.txt";

export class UnityProjectInspector implements EngineProjectInspector {
  async inspect(extractedRoot: string): Promise<EngineProjectInspection> {
    const files = await listProjectFiles(extractedRoot);
    const manifests = files.filter((file) => file === VERSION_FILE || file.endsWith(`/${VERSION_FILE}`));
    if (manifests.length !== 1) {
      throw new EngineBuildError(
        manifests.length === 0 ? "PROJECT_NOT_FOUND" : "MULTIPLE_PROJECTS",
        manifests.length === 0
          ? "未找到唯一的 ProjectSettings/ProjectVersion.txt"
          : "归档中包含多个 Unity 工程",
        "validation",
      );
    }

    const marker = manifests[0];
    const rootRelative = marker.slice(0, -VERSION_FILE.length).replace(/\/$/, "");
    const projectRoot = rootRelative ? join(extractedRoot, ...rootRelative.split("/")) : extractedRoot;
    const versionContents = await readFile(join(projectRoot, VERSION_FILE), "utf8");
    const editorVersion = /^\s*m_EditorVersion:\s*(\S+)\s*$/m.exec(versionContents)?.[1];
    if (!editorVersion) {
      throw new EngineBuildError("ENGINE_VERSION_UNKNOWN", "无法读取 Unity 编辑器版本", "validation");
    }
    if (
      editorVersion !== SUPPORTED_UNITY_EDITOR_PREFIX &&
      !editorVersion.startsWith(`${SUPPORTED_UNITY_EDITOR_PREFIX}.`)
    ) {
      throw new EngineBuildError(
        "ENGINE_VERSION_MISMATCH",
        `工程版本为 Unity ${editorVersion}，服务器基线为 Unity 6.3（${SUPPORTED_UNITY_EDITOR_PREFIX}.x）`,
        "validation",
      );
    }

    try {
      if (!(await stat(join(projectRoot, "Assets"))).isDirectory()) throw new Error();
    } catch {
      throw new EngineBuildError("INVALID_UNITY_PROJECT", "Unity 工程缺少 Assets 目录", "validation");
    }

    let name = basename(projectRoot);
    try {
      const settings = await readFile(join(projectRoot, "ProjectSettings", "ProjectSettings.asset"), "utf8");
      const productName = /^\s*productName:\s*(.+?)\s*$/m.exec(settings)?.[1]?.trim();
      if (productName) name = productName.replace(/^['"]|['"]$/g, "");
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
    }
    return { projectRoot, name };
  }
}
