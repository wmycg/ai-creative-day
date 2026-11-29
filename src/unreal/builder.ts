import { mkdir, stat } from "node:fs/promises";
import { basename, join } from "node:path";
import {
  EngineBuildError,
  type EngineBuildAdapter,
  type EngineBuildContext,
  type EngineBuildResult,
} from "@ai-creative-day/engine-sdk";
import {
  runCommand,
  type CommandOptions,
  type CommandRunner,
} from "../godot/exporter.js";
import { enablePixelStreaming2, SUPPORTED_UNREAL_VERSION } from "./project.js";

export interface UnrealWin64BuilderOptions {
  runUatPath?: string;
  commandRunner?: CommandRunner;
}

export async function verifyUnrealWin64Artifacts(
  artifactDir: string,
  entrypoint: string,
): Promise<void> {
  try {
    const executable = await stat(join(artifactDir, ...entrypoint.split("/")));
    if (!executable.isFile() || executable.size === 0) throw new Error();
  } catch {
    throw new EngineBuildError(
      "UNREAL_PACKAGE_INCOMPLETE",
      `Win64 打包产物缺少 ${entrypoint}`,
      "verify",
    );
  }
}

export class UnrealWin64Builder implements EngineBuildAdapter {
  private readonly runUatPath: string;
  private readonly commandRunner: CommandRunner;

  constructor(options: UnrealWin64BuilderOptions = {}) {
    this.runUatPath = options.runUatPath ?? process.env.UNREAL_UAT_PATH ?? "RunUAT.bat";
    this.commandRunner = options.commandRunner ?? runCommand;
  }

  private runUat(args: string[], options: CommandOptions) {
    if (process.platform === "win32" && /\.(?:bat|cmd)$/i.test(this.runUatPath)) {
      return this.commandRunner(process.env.ComSpec ?? "cmd.exe", ["/d", "/c", this.runUatPath, ...args], options);
    }
    return this.commandRunner(this.runUatPath, args, options);
  }

  async build(context: EngineBuildContext): Promise<EngineBuildResult> {
    if (context.engineVersion !== SUPPORTED_UNREAL_VERSION) {
      throw new EngineBuildError(
        "ENGINE_VERSION_MISMATCH",
        `Unreal 构建适配器仅支持 ${SUPPORTED_UNREAL_VERSION}`,
        "engine",
      );
    }
    const projectFiles = await import("node:fs/promises").then(({ readdir }) =>
      readdir(context.projectDir),
    );
    const descriptor = projectFiles.find((file) => file.endsWith(".uproject"));
    if (!descriptor) {
      throw new EngineBuildError("PROJECT_NOT_FOUND", "构建副本缺少 .uproject", "prepare");
    }
    const projectName = basename(descriptor, ".uproject");
    const projectFile = join(context.projectDir, descriptor);
    await enablePixelStreaming2(projectFile);
    await mkdir(context.outputDir, { recursive: true });

    const args = [
      "BuildCookRun",
      `-project=${projectFile}`,
      "-noP4",
      "-platform=Win64",
      "-clientconfig=Shipping",
      "-cook",
      "-allmaps",
      "-build",
      "-stage",
      "-pak",
      "-archive",
      `-archivedirectory=${context.outputDir}`,
      "-unattended",
      "-utf8output",
    ];
    context.onLog(`\n$ ${this.runUatPath} ${args.join(" ")}\n`);
    let result;
    try {
      result = await this.runUat(args, {
        cwd: context.projectDir,
        timeoutMs: context.timeoutMs,
        onOutput: context.onLog,
      });
    } catch (error) {
      throw new EngineBuildError("RUN_UAT_NOT_FOUND", `无法启动 RunUAT: ${this.runUatPath}`, "engine", {
        cause: error,
      });
    }
    if (result.timedOut) {
      throw new EngineBuildError("UNREAL_BUILD_TIMEOUT", "Unreal BuildCookRun 超时", "build");
    }
    if (result.code !== 0 || result.signal) {
      const detail = (result.stderr || result.stdout).trim().slice(-4_000);
      throw new EngineBuildError(
        "UNREAL_BUILD_FAILED",
        `RunUAT BuildCookRun 失败（退出码 ${result.code ?? "无"}）${detail ? `\n${detail}` : ""}`,
        "build",
      );
    }

    return {
      artifactDir: context.outputDir,
      entrypoint: `Windows/${projectName}.exe`,
      runtime: "win64-pixel-streaming",
      logFile: context.logFile,
    };
  }
}
