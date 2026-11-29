import type {
  EngineBuildAdapter,
  EngineBuildContext,
  EngineBuildResult,
} from "@ai-creative-day/engine-sdk";

export const SUPPORTED_GODOT_VERSION = "4.7.2";
export const GODOT_WEB_PRESET = "Web";

export type BuildStage =
  | "upload"
  | "validation"
  | "prepare"
  | "engine"
  | "export"
  | "verify"
  | "publish"
  | "complete";

export type BuildStatus = "queued" | "running" | "succeeded" | "failed";

export interface BuildFailure {
  code: string;
  message: string;
}

export interface GodotBuildRecord {
  id: string;
  projectId: string;
  engine: "godot";
  engineVersion: string;
  sourceFilename: string;
  status: BuildStatus;
  stage: BuildStage;
  createdAt: string;
  startedAt?: string;
  finishedAt?: string;
  error?: BuildFailure;
  entrypoint?: string;
  runtime?: "web";
}

export interface GodotProjectRecord {
  id: string;
  name: string;
  createdAt: string;
  currentBuildId: string | null;
  latestBuildId: string | null;
}

export interface GodotBuildContext extends EngineBuildContext {}

export interface GodotBuildResult extends EngineBuildResult {
  runtime: "web";
}

export interface GodotBuildAdapter extends EngineBuildAdapter {
  build(context: GodotBuildContext): Promise<GodotBuildResult>;
}

export class GodotBuildError extends Error {
  constructor(
    public readonly code: string,
    message: string,
    public readonly stage: BuildStage,
    options?: ErrorOptions,
  ) {
    super(message, options);
    this.name = "GodotBuildError";
  }
}
