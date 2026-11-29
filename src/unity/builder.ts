import { createReadStream } from "node:fs";
import { mkdir, readFile, stat, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { listProjectFiles } from "../build/files.js";
import {
  EngineBuildError,
  type EngineBuildAdapter,
  type EngineBuildContext,
  type EngineBuildResult,
} from "@ai-creative-day/engine-sdk";
import { runCommand, type CommandRunner } from "../godot/exporter.js";
import { SUPPORTED_UNITY_VERSION } from "./project.js";

const EDITOR_SCRIPT = `using System;
using System.IO;
using System.Linq;
using UnityEditor;
using UnityEditor.Build.Reporting;
using UnityEngine;

public static class PlatformWebBuild
{
    public static void Build()
    {
        try
        {
            string outputPath = Environment.GetEnvironmentVariable("PLATFORM_WEB_BUILD_OUTPUT");
            if (string.IsNullOrEmpty(outputPath))
                throw new Exception("PLATFORM_WEB_BUILD_OUTPUT is not set");

            string[] scenes = EditorBuildSettings.scenes
                .Where(scene => scene.enabled)
                .Select(scene => scene.path)
                .ToArray();
            if (scenes.Length == 0)
                throw new Exception("No enabled scenes in EditorBuildSettings");

            Directory.CreateDirectory(outputPath);
            PlayerSettings.WebGL.compressionFormat = WebGLCompressionFormat.Disabled;
            BuildPlayerOptions options = new BuildPlayerOptions
            {
                scenes = scenes,
                locationPathName = outputPath,
                target = BuildTarget.WebGL,
                options = BuildOptions.None
            };
            BuildReport report = BuildPipeline.BuildPlayer(options);
            BuildSummary summary = report.summary;
            Debug.Log($"Platform Web build: {summary.result}, size={summary.totalSize}, errors={summary.totalErrors}");
            EditorApplication.Exit(summary.result == BuildResult.Succeeded ? 0 : 1);
        }
        catch (Exception exception)
        {
            Debug.LogError($"Platform Web build failed: {exception}");
            EditorApplication.Exit(1);
        }
    }
}
`;

export interface UnityWebBuilderOptions {
  enginePath?: string;
  commandRunner?: CommandRunner;
}

async function relayUnityLog(path: string, onLog: (text: string) => void): Promise<void> {
  try {
    for await (const chunk of createReadStream(path)) onLog(chunk.toString("utf8"));
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
  }
}

export async function verifyUnityWebArtifacts(artifactDir: string): Promise<void> {
  try {
    const entry = await stat(join(artifactDir, "index.html"));
    if (!entry.isFile() || entry.size === 0) throw new Error();
  } catch {
    throw new EngineBuildError("UNITY_EXPORT_INCOMPLETE", "Unity Web 产物缺少 index.html", "verify");
  }

  const files = await listProjectFiles(artifactDir);
  const required = [
    { label: "WASM", match: (file: string) => file.endsWith(".wasm") },
    { label: "DATA", match: (file: string) => file.endsWith(".data") },
    { label: "LOADER", match: (file: string) => file.endsWith(".loader.js") },
    { label: "FRAMEWORK", match: (file: string) => file.endsWith(".framework.js") },
  ];
  for (const requirement of required) {
    if (!files.some(requirement.match)) {
      throw new EngineBuildError(
        "UNITY_EXPORT_INCOMPLETE",
        `Unity Web 产物缺少 ${requirement.label} 文件`,
        "verify",
      );
    }
  }
}

export class UnityWebBuilder implements EngineBuildAdapter {
  private readonly enginePath: string;
  private readonly commandRunner: CommandRunner;

  constructor(options: UnityWebBuilderOptions = {}) {
    this.enginePath = options.enginePath ?? process.env.UNITY_PATH ?? "Unity";
    this.commandRunner = options.commandRunner ?? runCommand;
  }

  async build(context: EngineBuildContext): Promise<EngineBuildResult> {
    if (context.engineVersion !== SUPPORTED_UNITY_VERSION) {
      throw new EngineBuildError(
        "ENGINE_VERSION_MISMATCH",
        `Unity 构建适配器仅支持 ${SUPPORTED_UNITY_VERSION}`,
        "engine",
      );
    }
    const editorDir = join(context.projectDir, "Assets", "PlatformBuild", "Editor");
    await mkdir(editorDir, { recursive: true });
    await writeFile(join(editorDir, "PlatformWebBuild.cs"), EDITOR_SCRIPT, "utf8");
    await mkdir(context.outputDir, { recursive: true });

    const unityLog = `${context.logFile}.unity`;
    const args = [
      "-batchmode",
      "-nographics",
      "-quit",
      "-projectPath",
      context.projectDir,
      "-buildTarget",
      "WebGL",
      "-executeMethod",
      "PlatformWebBuild.Build",
      "-logFile",
      unityLog,
    ];
    context.onLog(`\n$ ${this.enginePath} ${args.join(" ")}\n`);
    let result;
    try {
      result = await this.commandRunner(this.enginePath, args, {
        cwd: context.projectDir,
        timeoutMs: context.timeoutMs,
        env: { PLATFORM_WEB_BUILD_OUTPUT: context.outputDir },
        onOutput: context.onLog,
      });
    } catch (error) {
      throw new EngineBuildError("UNITY_NOT_FOUND", `无法启动 Unity: ${this.enginePath}`, "engine", {
        cause: error,
      });
    }
    await relayUnityLog(unityLog, context.onLog);

    if (result.timedOut) {
      throw new EngineBuildError("UNITY_BUILD_TIMEOUT", "Unity Web 构建超时", "export");
    }
    if (result.code !== 0 || result.signal) {
      const detail = (result.stderr || result.stdout).trim().slice(-4_000);
      throw new EngineBuildError(
        "UNITY_BUILD_FAILED",
        `Unity Web 构建失败（退出码 ${result.code ?? "无"}）${detail ? `\n${detail}` : ""}`,
        "export",
      );
    }

    return {
      artifactDir: context.outputDir,
      entrypoint: "index.html",
      runtime: "web",
      logFile: unityLog,
    };
  }
}
