import { spawn } from "node:child_process";
import { createReadStream, createWriteStream } from "node:fs";
import { mkdir, readdir, stat } from "node:fs/promises";
import { homedir } from "node:os";
import { join } from "node:path";
import { pipeline } from "node:stream/promises";
import { constants, createGzip } from "node:zlib";
import { configureSingleThreadWebExport } from "./project.js";
import {
  GODOT_WEB_PRESET,
  SUPPORTED_GODOT_VERSION,
  GodotBuildError,
  type GodotBuildAdapter,
  type GodotBuildContext,
  type GodotBuildResult,
} from "./types.js";

export interface CommandResult {
  code: number | null;
  signal: NodeJS.Signals | null;
  stdout: string;
  stderr: string;
  timedOut: boolean;
}

export interface CommandOptions {
  cwd: string;
  timeoutMs: number;
  env?: Record<string, string>;
  onOutput: (text: string) => void;
}

export type CommandRunner = (
  command: string,
  args: string[],
  options: CommandOptions,
) => Promise<CommandResult>;

function appendTail(current: string, chunk: string): string {
  return `${current}${chunk}`.slice(-64_000);
}

export const runCommand: CommandRunner = (command, args, options) =>
  new Promise((resolve, reject) => {
    const child = spawn(command, args, {
      cwd: options.cwd,
      shell: false,
      windowsHide: true,
      env: options.env ? { ...process.env, ...options.env } : process.env,
      stdio: ["ignore", "pipe", "pipe"],
    });
    let stdout = "";
    let stderr = "";
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      child.kill("SIGTERM");
    }, options.timeoutMs);

    child.stdout.on("data", (chunk: Buffer) => {
      const text = chunk.toString("utf8");
      stdout = appendTail(stdout, text);
      options.onOutput(text);
    });
    child.stderr.on("data", (chunk: Buffer) => {
      const text = chunk.toString("utf8");
      stderr = appendTail(stderr, text);
      options.onOutput(text);
    });
    child.once("error", (error) => {
      clearTimeout(timer);
      reject(error);
    });
    child.once("close", (code, signal) => {
      clearTimeout(timer);
      resolve({ code, signal, stdout, stderr, timedOut });
    });
  });

export interface GodotWebExporterOptions {
  enginePath?: string;
  expectedVersion?: string;
  templatesDir?: string;
  commandRunner?: CommandRunner;
}

function defaultTemplatesDir(version: string): string {
  const folder = `${version}.stable`;
  if (process.platform === "win32") {
    return join(process.env.APPDATA ?? join(homedir(), "AppData", "Roaming"), "Godot", "export_templates", folder);
  }
  if (process.platform === "darwin") {
    return join(homedir(), "Library", "Application Support", "Godot", "export_templates", folder);
  }
  return join(homedir(), ".local", "share", "godot", "export_templates", folder);
}

async function isDirectory(path: string): Promise<boolean> {
  try {
    return (await stat(path)).isDirectory();
  } catch {
    return false;
  }
}

export async function verifyWebArtifacts(artifactDir: string): Promise<void> {
  const requiredFiles = ["index.html", "index.js", "index.wasm", "index.pck"];
  for (const file of requiredFiles) {
    let valid = false;
    try {
      const fileStat = await stat(join(artifactDir, file));
      valid = fileStat.isFile() && fileStat.size > 0;
    } catch {
      // Report one stable error for both missing and unreadable files.
    }
    if (!valid) {
      throw new GodotBuildError(
        "EXPORT_INCOMPLETE",
        `Web 构建产物缺失或为空: ${file}`,
        "verify",
      );
    }
  }
}

export async function compressWebArtifacts(artifactDir: string): Promise<void> {
  const compressibleExtension = /\.(?:html|js|json|pck|svg|wasm)$/;
  const entries = await readdir(artifactDir, { withFileTypes: true });
  for (const entry of entries) {
    const path = join(artifactDir, entry.name);
    if (entry.isDirectory()) {
      await compressWebArtifacts(path);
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

export class GodotWebExporter implements GodotBuildAdapter {
  private readonly enginePath: string;
  private readonly expectedVersion: string;
  private readonly templatesDir: string;
  private readonly commandRunner: CommandRunner;

  constructor(options: GodotWebExporterOptions = {}) {
    this.enginePath = options.enginePath ?? process.env.GODOT_PATH ?? "godot";
    this.expectedVersion = options.expectedVersion ?? SUPPORTED_GODOT_VERSION;
    this.templatesDir =
      options.templatesDir ?? process.env.GODOT_TEMPLATES_DIR ?? defaultTemplatesDir(this.expectedVersion);
    this.commandRunner = options.commandRunner ?? runCommand;
  }

  private async assertEnvironment(cwd: string, onLog: (text: string) => void): Promise<void> {
    if (!(await isDirectory(this.templatesDir))) {
      throw new GodotBuildError(
        "EXPORT_TEMPLATES_MISSING",
        `未找到 Godot ${this.expectedVersion} Web 导出模板目录: ${this.templatesDir}`,
        "engine",
      );
    }

    onLog(`$ ${this.enginePath} --version\n`);
    let result: CommandResult;
    try {
      result = await this.commandRunner(this.enginePath, ["--version"], {
        cwd,
        timeoutMs: 30_000,
        onOutput: onLog,
      });
    } catch (error) {
      throw new GodotBuildError(
        "ENGINE_NOT_FOUND",
        `无法启动 Godot 可执行文件: ${this.enginePath}`,
        "engine",
        { cause: error },
      );
    }
    const version = result.stdout.trim();
    if (result.code !== 0 || !version.startsWith(`${this.expectedVersion}.`)) {
      throw new GodotBuildError(
        "ENGINE_VERSION_MISMATCH",
        `服务器 Godot 版本不匹配，期望 ${this.expectedVersion}，实际为 ${version || "未知"}`,
        "engine",
      );
    }
    onLog(`Using export templates: ${this.templatesDir}\n`);
  }

  async build(context: GodotBuildContext): Promise<GodotBuildResult> {
    if (context.engineVersion !== this.expectedVersion) {
      throw new GodotBuildError(
        "ENGINE_VERSION_MISMATCH",
        `请求版本 ${context.engineVersion} 与适配器版本 ${this.expectedVersion} 不一致`,
        "engine",
      );
    }
    await this.assertEnvironment(context.projectDir, context.onLog);
    await mkdir(context.outputDir, { recursive: true });
    await configureSingleThreadWebExport(context.projectDir);

    const entrypoint = join(context.outputDir, "index.html");
    const args = [
      "--headless",
      "--path",
      context.projectDir,
      "--export-release",
      GODOT_WEB_PRESET,
      entrypoint,
    ];
    context.onLog(`\n$ ${this.enginePath} ${args.join(" ")}\n`);
    let result: CommandResult;
    try {
      result = await this.commandRunner(this.enginePath, args, {
        cwd: context.projectDir,
        timeoutMs: context.timeoutMs,
        onOutput: context.onLog,
      });
    } catch (error) {
      throw new GodotBuildError("EXPORT_FAILED", "Godot Web 导出进程无法启动", "export", {
        cause: error,
      });
    }

    if (result.timedOut) {
      throw new GodotBuildError("EXPORT_TIMEOUT", "Godot Web 导出超时", "export");
    }
    if (result.code !== 0 || result.signal) {
      const detail = (result.stderr || result.stdout).trim().slice(-4_000);
      throw new GodotBuildError(
        "EXPORT_FAILED",
        `Godot Web 导出失败（退出码 ${result.code ?? "无"}）${detail ? `\n${detail}` : ""}`,
        "export",
      );
    }

    return {
      artifactDir: context.outputDir,
      entrypoint: "index.html",
      runtime: "web",
      logFile: context.logFile,
    };
  }
}
