import { randomUUID } from "node:crypto";
import { appendFileSync } from "node:fs";
import {
  cp,
  mkdir,
  readFile,
  rename,
  rm,
  writeFile,
} from "node:fs/promises";
import { basename, dirname, join, relative } from "node:path";
import { extractProjectArchive, type ArchiveLimits } from "./archive.js";
import { GodotWebExporter, compressWebArtifacts, verifyWebArtifacts } from "./exporter.js";
import { inspectGodotProject } from "./project.js";
import {
  SUPPORTED_GODOT_VERSION,
  GodotBuildError,
  type BuildStage,
  type GodotBuildAdapter,
  type GodotBuildRecord,
  type GodotProjectRecord,
} from "./types.js";

interface ServiceState {
  version: 1;
  projects: Record<string, GodotProjectRecord>;
  builds: Record<string, GodotBuildRecord>;
}

export interface GodotBuildServiceOptions {
  dataDir: string;
  exporter?: GodotBuildAdapter;
  buildTimeoutMs?: number;
  archiveLimits?: ArchiveLimits;
}

export interface EnqueueArchiveInput {
  temporaryArchivePath: string;
  originalFilename: string;
  projectId?: string;
}

const EMPTY_STATE: ServiceState = { version: 1, projects: {}, builds: {} };

function safeFilename(filename: string): string {
  const normalized = filename.replaceAll("\\", "/").split("/").pop()?.trim();
  return (normalized || "project.zip").slice(0, 240);
}

function projectNameFromFilename(filename: string): string {
  return basename(filename, ".zip").trim().slice(0, 120) || "Godot Project";
}

export class GodotBuildService {
  readonly releasesRoot: string;
  readonly incomingRoot: string;

  private readonly exporter: GodotBuildAdapter;
  private readonly buildTimeoutMs: number;
  private readonly archiveLimits: ArchiveLimits;
  private readonly uploadsRoot: string;
  private readonly workRoot: string;
  private readonly logsRoot: string;
  private readonly stateFile: string;
  private state: ServiceState = structuredClone(EMPTY_STATE);
  private readonly queue: string[] = [];
  private pumping = false;
  private persistence: Promise<void> = Promise.resolve();
  private readonly idleWaiters = new Set<() => void>();

  constructor(private readonly options: GodotBuildServiceOptions) {
    this.exporter = options.exporter ?? new GodotWebExporter();
    this.buildTimeoutMs = options.buildTimeoutMs ?? 20 * 60 * 1_000;
    this.archiveLimits = options.archiveLimits ?? {
      maxEntries: 30_000,
      maxExtractedBytes: 4 * 1024 * 1024 * 1024,
    };
    this.uploadsRoot = join(options.dataDir, "uploads");
    this.incomingRoot = join(options.dataDir, "incoming");
    this.workRoot = join(options.dataDir, "work");
    this.logsRoot = join(options.dataDir, "logs");
    this.releasesRoot = join(options.dataDir, "releases");
    this.stateFile = join(options.dataDir, "state.json");
  }

  async init(): Promise<void> {
    await Promise.all([
      mkdir(this.uploadsRoot, { recursive: true }),
      mkdir(this.incomingRoot, { recursive: true }),
      mkdir(this.workRoot, { recursive: true }),
      mkdir(this.logsRoot, { recursive: true }),
      mkdir(this.releasesRoot, { recursive: true }),
    ]);

    try {
      this.state = JSON.parse(await readFile(this.stateFile, "utf8")) as ServiceState;
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
    }

    let recovered = false;
    for (const build of Object.values(this.state.builds)) {
      if (build.status !== "queued" && build.status !== "running") continue;
      build.status = "failed";
      build.finishedAt = new Date().toISOString();
      build.error = {
        code: "WORKER_RESTARTED",
        message: "构建工作节点重启，任务已停止；已发布版本不受影响",
      };
      this.appendLog(build.id, "\nBuild interrupted by worker restart.\n");
      recovered = true;
    }
    if (recovered) await this.persist();
  }

  async enqueueArchive(input: EnqueueArchiveInput): Promise<{
    project: GodotProjectRecord;
    build: GodotBuildRecord;
  }> {
    const originalFilename = safeFilename(input.originalFilename);
    if (!originalFilename.toLowerCase().endsWith(".zip")) {
      throw new GodotBuildError("INVALID_ARCHIVE", "上传文件必须是 .zip 原工程归档", "upload");
    }

    let project: GodotProjectRecord;
    if (input.projectId) {
      const existing = this.state.projects[input.projectId];
      if (!existing) {
        throw new GodotBuildError("PROJECT_NOT_FOUND", "Godot 工程不存在", "upload");
      }
      project = existing;
    } else {
      const now = new Date().toISOString();
      project = {
        id: randomUUID(),
        name: projectNameFromFilename(originalFilename),
        createdAt: now,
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

    const build: GodotBuildRecord = {
      id: buildId,
      projectId: project.id,
      engine: "godot",
      engineVersion: SUPPORTED_GODOT_VERSION,
      sourceFilename: originalFilename,
      status: "queued",
      stage: "upload",
      createdAt: new Date().toISOString(),
    };
    this.state.builds[buildId] = build;
    project.latestBuildId = buildId;
    this.queue.push(buildId);
    this.appendLog(buildId, `Queued ${originalFilename}\nEngine baseline: ${SUPPORTED_GODOT_VERSION}\n`);
    await this.persist();
    void this.pump();
    return { project: structuredClone(project), build: structuredClone(build) };
  }

  listProjects(): GodotProjectRecord[] {
    return structuredClone(
      Object.values(this.state.projects).sort((a, b) => b.createdAt.localeCompare(a.createdAt)),
    );
  }

  getProject(projectId: string): GodotProjectRecord {
    const project = this.state.projects[projectId];
    if (!project) throw new GodotBuildError("PROJECT_NOT_FOUND", "Godot 工程不存在", "upload");
    return structuredClone(project);
  }

  getBuild(buildId: string): GodotBuildRecord {
    const build = this.state.builds[buildId];
    if (!build) throw new GodotBuildError("BUILD_NOT_FOUND", "构建任务不存在", "upload");
    return structuredClone(build);
  }

  listBuilds(projectId: string): GodotBuildRecord[] {
    this.getProject(projectId);
    return structuredClone(
      Object.values(this.state.builds)
        .filter((build) => build.projectId === projectId)
        .sort((a, b) => b.createdAt.localeCompare(a.createdAt)),
    );
  }

  getCurrentRelease(projectId: string): { project: GodotProjectRecord; build: GodotBuildRecord } | null {
    const project = this.getProject(projectId);
    if (!project.currentBuildId) return null;
    const build = this.state.builds[project.currentBuildId];
    if (!build || build.status !== "succeeded") return null;
    return { project, build: structuredClone(build) };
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
      while (this.queue.length > 0) {
        const buildId = this.queue.shift()!;
        await this.processBuild(buildId);
      }
    } finally {
      this.pumping = false;
      for (const resolve of this.idleWaiters) resolve();
      this.idleWaiters.clear();
    }
  }

  private async setStage(build: GodotBuildRecord, stage: BuildStage): Promise<void> {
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
    let stage: BuildStage = "validation";

    build.status = "running";
    build.startedAt = new Date().toISOString();
    delete build.error;
    await this.setStage(build, stage);

    try {
      await extractProjectArchive(archivePath, extractedDir, this.archiveLimits);
      const inspection = await inspectGodotProject(extractedDir);
      project.name = inspection.name;
      await this.persist();

      stage = "prepare";
      await this.setStage(build, stage);
      await cp(inspection.projectRoot, buildProjectDir, {
        recursive: true,
        filter: (source) => {
          const path = relative(inspection.projectRoot, source).replaceAll("\\", "/");
          const firstSegment = path.split("/")[0];
          return firstSegment !== ".git" && firstSegment !== ".godot";
        },
      });

      stage = "export";
      await this.setStage(build, stage);
      const result = await this.exporter.build({
        projectDir: buildProjectDir,
        engineVersion: SUPPORTED_GODOT_VERSION,
        outputDir: artifactDir,
        logFile: join(this.logsRoot, `${buildId}.log`),
        timeoutMs: this.buildTimeoutMs,
        onLog: (text) => this.appendLog(buildId, text),
      });

      stage = "verify";
      await this.setStage(build, stage);
      await verifyWebArtifacts(result.artifactDir);
      await compressWebArtifacts(result.artifactDir);

      stage = "publish";
      await this.setStage(build, stage);
      const releaseDir = join(this.releasesRoot, project.id, buildId);
      await mkdir(dirname(releaseDir), { recursive: true });
      await rename(result.artifactDir, releaseDir);

      build.entrypoint = result.entrypoint;
      build.runtime = result.runtime;
      build.status = "succeeded";
      build.finishedAt = new Date().toISOString();
      project.currentBuildId = build.id;
      await this.setStage(build, "complete");
      this.appendLog(buildId, `Published ${project.id}/${buildId}/index.html\n`);
    } catch (cause) {
      const error =
        cause instanceof GodotBuildError
          ? cause
          : new GodotBuildError(
              "BUILD_FAILED",
              cause instanceof Error ? cause.message : String(cause),
              stage,
              { cause },
            );
      build.status = "failed";
      build.stage = error.stage;
      build.error = { code: error.code, message: error.message };
      build.finishedAt = new Date().toISOString();
      this.appendLog(build.id, `\n[${error.code}] ${error.message}\n`);
      await this.persist();
    } finally {
      await rm(workDir, { recursive: true, force: true });
    }
  }
}
