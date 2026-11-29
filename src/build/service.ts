import { randomUUID } from "node:crypto";
import { appendFileSync } from "node:fs";
import { cp, mkdir, readFile, rename, rm, writeFile } from "node:fs/promises";
import { basename, dirname, join, relative } from "node:path";
import { extractProjectArchive, type ArchiveLimits } from "../godot/archive.js";
import { compressWebPackage } from "@ai-creative-day/engine-sdk";
import {
  EngineBuildError,
  type EngineBuildAdapter,
  type EngineBuildRecord,
  type EngineBuildStage,
  type EngineKind,
  type EngineProjectInspector,
  type EngineProjectRecord,
  type EngineBuildResult,
  type StartupCheckInput,
} from "@ai-creative-day/engine-sdk";

interface BuildServiceState {
  version: 1;
  projects: Record<string, EngineProjectRecord>;
  builds: Record<string, EngineBuildRecord>;
}

export interface EngineBuildServiceOptions {
  engine: Exclude<EngineKind, "godot">;
  engineVersion: string;
  dataDir: string;
  adapter: EngineBuildAdapter;
  inspector: EngineProjectInspector;
  verifyArtifacts: (artifactDir: string, result: EngineBuildResult) => Promise<void>;
  startupCheck?: (input: StartupCheckInput) => Promise<void>;
  buildTimeoutMs?: number;
  archiveLimits?: ArchiveLimits;
}

export interface EngineEnqueueInput {
  temporaryArchivePath: string;
  originalFilename: string;
  projectId?: string;
}

function isBuildError(error: unknown): error is EngineBuildError {
  return (
    error instanceof Error &&
    "code" in error &&
    "stage" in error &&
    typeof (error as { code?: unknown }).code === "string" &&
    typeof (error as { stage?: unknown }).stage === "string"
  );
}

function safeFilename(filename: string): string {
  return (filename.replaceAll("\\", "/").split("/").pop()?.trim() || "project.zip").slice(0, 240);
}

export class EngineBuildService {
  readonly incomingRoot: string;
  readonly releasesRoot: string;

  private readonly uploadsRoot: string;
  private readonly workRoot: string;
  private readonly logsRoot: string;
  private readonly stateFile: string;
  private readonly buildTimeoutMs: number;
  private readonly archiveLimits: ArchiveLimits;
  private state: BuildServiceState = { version: 1, projects: {}, builds: {} };
  private readonly queue: string[] = [];
  private pumping = false;
  private persistence: Promise<void> = Promise.resolve();
  private readonly idleWaiters = new Set<() => void>();

  constructor(private readonly options: EngineBuildServiceOptions) {
    this.incomingRoot = join(options.dataDir, "incoming");
    this.uploadsRoot = join(options.dataDir, "uploads");
    this.workRoot = join(options.dataDir, "work");
    this.logsRoot = join(options.dataDir, "logs");
    this.releasesRoot = join(options.dataDir, "releases");
    this.stateFile = join(options.dataDir, "state.json");
    this.buildTimeoutMs = options.buildTimeoutMs ?? 30 * 60 * 1_000;
    this.archiveLimits = options.archiveLimits ?? {
      maxEntries: 50_000,
      maxExtractedBytes: 20 * 1024 * 1024 * 1024,
    };
  }

  async init(): Promise<void> {
    await Promise.all(
      [this.incomingRoot, this.uploadsRoot, this.workRoot, this.logsRoot, this.releasesRoot].map(
        (directory) => mkdir(directory, { recursive: true }),
      ),
    );
    try {
      this.state = JSON.parse(await readFile(this.stateFile, "utf8")) as BuildServiceState;
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
    }

    let recovered = false;
    for (const build of Object.values(this.state.builds)) {
      if (build.status !== "queued" && build.status !== "running") continue;
      build.status = "failed";
      build.finishedAt = new Date().toISOString();
      build.error = { code: "WORKER_RESTARTED", message: "工作节点重启；已发布版本保持不变" };
      this.appendLog(build.id, "\nBuild interrupted by worker restart.\n");
      recovered = true;
    }
    if (recovered) await this.persist();
  }

  async enqueueArchive(input: EngineEnqueueInput): Promise<{
    project: EngineProjectRecord;
    build: EngineBuildRecord;
  }> {
    const originalFilename = safeFilename(input.originalFilename);
    if (!originalFilename.toLowerCase().endsWith(".zip")) {
      throw new EngineBuildError("INVALID_ARCHIVE", "上传文件必须是 .zip 原工程归档", "upload");
    }

    let project: EngineProjectRecord;
    if (input.projectId) {
      const existing = this.state.projects[input.projectId];
      if (!existing) throw new EngineBuildError("PROJECT_NOT_FOUND", "工程不存在", "upload");
      project = existing;
    } else {
      project = {
        id: randomUUID(),
        engine: this.options.engine,
        name: basename(originalFilename, ".zip").slice(0, 120) || `${this.options.engine} project`,
        createdAt: new Date().toISOString(),
        currentBuildId: null,
        latestBuildId: null,
      };
      this.state.projects[project.id] = project;
    }

    const buildId = randomUUID();
    const archivePath = join(this.uploadsRoot, project.id, `${buildId}.zip`);
    await mkdir(dirname(archivePath), { recursive: true });
    try {
      await rename(input.temporaryArchivePath, archivePath);
    } catch (error) {
      if (!input.projectId) delete this.state.projects[project.id];
      throw error;
    }

    const build: EngineBuildRecord = {
      id: buildId,
      projectId: project.id,
      engine: this.options.engine,
      engineVersion: this.options.engineVersion,
      sourceFilename: originalFilename,
      status: "queued",
      stage: "upload",
      createdAt: new Date().toISOString(),
    };
    this.state.builds[buildId] = build;
    project.latestBuildId = buildId;
    this.queue.push(buildId);
    this.appendLog(buildId, `Queued ${originalFilename}\nEngine baseline: ${this.options.engineVersion}\n`);
    await this.persist();
    void this.pump();
    return { project: structuredClone(project), build: structuredClone(build) };
  }

  listProjects(): EngineProjectRecord[] {
    return structuredClone(
      Object.values(this.state.projects).sort((a, b) => b.createdAt.localeCompare(a.createdAt)),
    );
  }

  getProject(projectId: string): EngineProjectRecord {
    const project = this.state.projects[projectId];
    if (!project) throw new EngineBuildError("PROJECT_NOT_FOUND", "工程不存在", "upload");
    return structuredClone(project);
  }

  getBuild(buildId: string): EngineBuildRecord {
    const build = this.state.builds[buildId];
    if (!build) throw new EngineBuildError("BUILD_NOT_FOUND", "构建任务不存在", "upload");
    return structuredClone(build);
  }

  listBuilds(projectId: string): EngineBuildRecord[] {
    this.getProject(projectId);
    return structuredClone(
      Object.values(this.state.builds)
        .filter((build) => build.projectId === projectId)
        .sort((a, b) => b.createdAt.localeCompare(a.createdAt)),
    );
  }

  getCurrentRelease(projectId: string): {
    project: EngineProjectRecord;
    build: EngineBuildRecord;
    releaseDir: string;
  } | null {
    const project = this.getProject(projectId);
    if (!project.currentBuildId) return null;
    const build = this.state.builds[project.currentBuildId];
    if (!build || build.status !== "succeeded") return null;
    return {
      project,
      build: structuredClone(build),
      releaseDir: join(this.releasesRoot, projectId, build.id),
    };
  }

  async readBuildLog(buildId: string): Promise<string> {
    this.getBuild(buildId);
    try {
      return await readFile(join(this.logsRoot, `${buildId}.log`), "utf8");
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === "ENOENT") return "";
      throw error;
    }
  }

  async waitForIdle(): Promise<void> {
    if (!this.pumping && this.queue.length === 0) return;
    await new Promise<void>((resolve) => this.idleWaiters.add(resolve));
  }

  private appendLog(buildId: string, text: string): void {
    appendFileSync(join(this.logsRoot, `${buildId}.log`), text, "utf8");
  }

  private async persist(): Promise<void> {
    const snapshot = JSON.stringify(this.state, null, 2);
    const write = async () => {
      const temporary = `${this.stateFile}.${randomUUID()}.tmp`;
      await writeFile(temporary, snapshot, "utf8");
      await rename(temporary, this.stateFile);
    };
    const operation = this.persistence.then(write, write);
    this.persistence = operation.catch(() => {});
    await operation;
  }

  private async pump(): Promise<void> {
    if (this.pumping) return;
    this.pumping = true;
    try {
      while (this.queue.length > 0) await this.processBuild(this.queue.shift()!);
    } finally {
      this.pumping = false;
      for (const resolve of this.idleWaiters) resolve();
      this.idleWaiters.clear();
    }
  }

  private async setStage(build: EngineBuildRecord, stage: EngineBuildStage): Promise<void> {
    build.stage = stage;
    this.appendLog(build.id, `\n[${new Date().toISOString()}] ${stage}\n`);
    await this.persist();
  }

  private async processBuild(buildId: string): Promise<void> {
    const build = this.state.builds[buildId];
    const project = this.state.projects[build.projectId];
    const workDir = join(this.workRoot, buildId);
    const extractedDir = join(workDir, "extracted");
    const buildProjectDir = join(workDir, "project");
    const artifactDir = join(workDir, "artifacts");
    const archivePath = join(this.uploadsRoot, project.id, `${buildId}.zip`);
    let stage: EngineBuildStage = "validation";
    build.status = "running";
    build.startedAt = new Date().toISOString();
    delete build.error;
    await this.setStage(build, stage);

    try {
      await extractProjectArchive(archivePath, extractedDir, this.archiveLimits);
      const inspection = await this.options.inspector.inspect(extractedDir);
      project.name = inspection.name;
      await this.persist();

      stage = "prepare";
      await this.setStage(build, stage);
      await cp(inspection.projectRoot, buildProjectDir, {
        recursive: true,
        filter: (source) => {
          const path = relative(inspection.projectRoot, source).replaceAll("\\", "/");
          const first = path.split("/")[0];
          return first !== ".git" && first !== ".godot" && first !== "Library" && first !== "Temp";
        },
      });

      stage = this.options.engine === "unity" ? "export" : "build";
      await this.setStage(build, stage);
      const result = await this.options.adapter.build({
        projectDir: buildProjectDir,
        engineVersion: this.options.engineVersion,
        outputDir: artifactDir,
        logFile: join(this.logsRoot, `${buildId}.log`),
        timeoutMs: this.buildTimeoutMs,
        onLog: (text) => this.appendLog(buildId, text),
      });

      stage = "verify";
      await this.setStage(build, stage);
      await this.options.verifyArtifacts(result.artifactDir, result);
      if (result.runtime === "web") await compressWebPackage(result.artifactDir);

      stage = "publish";
      await this.setStage(build, stage);
      const releaseDir = join(this.releasesRoot, project.id, buildId);
      await mkdir(dirname(releaseDir), { recursive: true });
      await rename(result.artifactDir, releaseDir);

      if (this.options.startupCheck) {
        stage = "startup";
        await this.setStage(build, stage);
        await this.options.startupCheck({
          projectId: project.id,
          buildId,
          releaseDir,
          entrypoint: result.entrypoint,
        });
      }

      build.entrypoint = result.entrypoint;
      build.runtime = result.runtime;
      build.status = "succeeded";
      build.finishedAt = new Date().toISOString();
      project.currentBuildId = buildId;
      await this.setStage(build, "complete");
      this.appendLog(buildId, `Published ${project.id}/${buildId}/${result.entrypoint}\n`);
    } catch (cause) {
      const error = isBuildError(cause)
        ? cause
        : new EngineBuildError(
            "BUILD_FAILED",
            cause instanceof Error ? cause.message : String(cause),
            stage,
            { cause },
          );
      build.status = "failed";
      build.stage = error.stage;
      build.error = { code: error.code, message: error.message };
      build.finishedAt = new Date().toISOString();
      this.appendLog(buildId, `\n[${error.code}] ${error.message}\n`);
      await this.persist();
    } finally {
      await rm(workDir, { recursive: true, force: true });
    }
  }
}
