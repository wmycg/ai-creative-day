export * from "./godot-web.js";

export type EngineKind = "godot" | "unity" | "unreal";
export type RuntimeKind = "web" | "win64-pixel-streaming";
export type EngineBuildStatus = "queued" | "running" | "succeeded" | "failed";
export type EngineBuildStage =
  | "upload"
  | "validation"
  | "prepare"
  | "engine"
  | "build"
  | "export"
  | "verify"
  | "publish"
  | "startup"
  | "complete";

export interface EngineBuildFailure {
  code: string;
  message: string;
}

export interface EngineProjectRecord {
  id: string;
  engine: EngineKind;
  name: string;
  createdAt: string;
  currentBuildId: string | null;
  latestBuildId: string | null;
}

export interface EngineBuildRecord {
  id: string;
  projectId: string;
  engine: EngineKind;
  engineVersion: string;
  sourceFilename: string;
  status: EngineBuildStatus;
  stage: EngineBuildStage;
  createdAt: string;
  startedAt?: string;
  finishedAt?: string;
  error?: EngineBuildFailure;
  entrypoint?: string;
  runtime?: RuntimeKind;
}

export interface EngineBuildContext {
  projectDir: string;
  engineVersion: string;
  outputDir: string;
  logFile: string;
  timeoutMs: number;
  onLog: (text: string) => void;
}

export interface EngineBuildResult {
  artifactDir: string;
  entrypoint: string;
  runtime: RuntimeKind;
  logFile: string;
}

export interface EngineBuildAdapter {
  build(context: EngineBuildContext): Promise<EngineBuildResult>;
}

export interface EngineProjectInspection {
  projectRoot: string;
  name: string;
}

export interface EngineProjectInspector {
  inspect(extractedRoot: string): Promise<EngineProjectInspection>;
}

export interface StartupCheckInput {
  projectId: string;
  buildId: string;
  releaseDir: string;
  entrypoint: string;
}

export class EngineBuildError extends Error {
  constructor(
    public readonly code: string,
    message: string,
    public readonly stage: EngineBuildStage,
    options?: ErrorOptions,
  ) {
    super(message, options);
    this.name = "EngineBuildError";
  }
}
