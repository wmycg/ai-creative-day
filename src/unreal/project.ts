import { readFile } from "node:fs/promises";
import { basename, join } from "node:path";
import { listProjectFiles } from "../build/files.js";
import {
  EngineBuildError,
  type EngineProjectInspection,
  type EngineProjectInspector,
} from "@ai-creative-day/engine-sdk";

export const SUPPORTED_UNREAL_VERSION = "5.8.3";

interface UnrealProjectDescriptor {
  EngineAssociation?: string;
  Plugins?: Array<{ Name?: string; Enabled?: boolean; [key: string]: unknown }>;
  [key: string]: unknown;
}

export class UnrealProjectInspector implements EngineProjectInspector {
  async inspect(extractedRoot: string): Promise<EngineProjectInspection> {
    const files = await listProjectFiles(extractedRoot);
    const manifests = files.filter((file) => file.endsWith(".uproject"));
    if (manifests.length !== 1) {
      throw new EngineBuildError(
        manifests.length === 0 ? "PROJECT_NOT_FOUND" : "MULTIPLE_PROJECTS",
        manifests.length === 0 ? "未找到唯一的 .uproject" : "归档中包含多个 Unreal 工程",
        "validation",
      );
    }

    const manifest = manifests[0];
    const projectRoot = join(extractedRoot, ...manifest.split("/").slice(0, -1));
    const name = basename(manifest, ".uproject");
    if (!/^[A-Za-z_][A-Za-z0-9_.-]*$/.test(name)) {
      throw new EngineBuildError(
        "INVALID_UNREAL_PROJECT",
        "Unreal 工程文件名只能包含字母、数字、下划线、点和连字符",
        "validation",
      );
    }

    let descriptor: UnrealProjectDescriptor;
    try {
      descriptor = JSON.parse(await readFile(join(projectRoot, `${name}.uproject`), "utf8")) as UnrealProjectDescriptor;
    } catch (error) {
      throw new EngineBuildError("INVALID_UNREAL_PROJECT", ".uproject JSON 无法解析", "validation", {
        cause: error,
      });
    }
    const association = descriptor.EngineAssociation;
    if (association !== "5.8" && association !== SUPPORTED_UNREAL_VERSION) {
      throw new EngineBuildError(
        association ? "ENGINE_VERSION_MISMATCH" : "ENGINE_VERSION_UNKNOWN",
        association
          ? `工程声明为 Unreal ${association}，服务器基线为 Unreal ${SUPPORTED_UNREAL_VERSION}`
          : ".uproject 未声明可识别的 EngineAssociation",
        "validation",
      );
    }
    return { projectRoot, name };
  }
}

export async function enablePixelStreaming2(projectFile: string): Promise<void> {
  const descriptor = JSON.parse(await readFile(projectFile, "utf8")) as UnrealProjectDescriptor;
  const plugins = descriptor.Plugins ?? [];
  const existing = plugins.find((plugin) => plugin.Name === "PixelStreaming2");
  if (existing) existing.Enabled = true;
  else plugins.push({ Name: "PixelStreaming2", Enabled: true });
  descriptor.Plugins = plugins;
  const { writeFile } = await import("node:fs/promises");
  await writeFile(projectFile, `${JSON.stringify(descriptor, null, 2)}\n`, "utf8");
}
