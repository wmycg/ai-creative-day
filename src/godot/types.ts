export const GODOT_PACKAGE_MODE = "prebuilt-web";

export type BuildStage =
  | "upload"
  | "validation"
  | "prepare"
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
