export interface UnrealSignallingConfig {
  command: string;
  args: string[];
  cwd?: string;
  env?: Record<string, string>;
}

export interface UnrealGpuNode {
  id: string;
  playerUrl: string;
  streamerUrl: string;
  readyUrl: string;
  signalling?: UnrealSignallingConfig;
}

export type UnrealSessionStatus = "queued" | "starting" | "ready" | "failed" | "closed";

export interface UnrealPublicSession {
  id: string;
  projectId: string;
  buildId: string;
  nodeId: string | null;
  status: UnrealSessionStatus;
  queuePosition: number | null;
  playerUrl: string | null;
  createdAt: string;
  updatedAt: string;
  error?: { code: string; message: string };
}

export interface UnrealLaunchInput {
  sessionId: string;
  node: UnrealGpuNode;
  executablePath: string;
  logFile: string;
  onExit: (message: string) => void;
}

export interface UnrealProcessHandle {
  stop(): Promise<void>;
}

export interface UnrealProcessLauncher {
  start(input: UnrealLaunchInput): Promise<UnrealProcessHandle>;
}
