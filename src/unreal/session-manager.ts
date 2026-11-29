import { randomUUID } from "node:crypto";
import { appendFileSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { EngineBuildError } from "@ai-creative-day/engine-sdk";
import { WindowsUnrealProcessLauncher } from "./process-launcher.js";
import type {
  UnrealGpuNode,
  UnrealProcessHandle,
  UnrealProcessLauncher,
  UnrealPublicSession,
  UnrealSessionStatus,
} from "./session-types.js";

interface InternalSession {
  id: string;
  token: string;
  projectId: string;
  buildId: string;
  executablePath: string;
  status: UnrealSessionStatus;
  nodeId: string | null;
  playerUrl: string | null;
  createdAt: string;
  updatedAt: string;
  lastHeartbeat: number;
  probe: boolean;
  handle?: UnrealProcessHandle;
  cleanup?: Promise<void>;
  error?: { code: string; message: string };
}

interface NodeState {
  config: UnrealGpuNode;
  activeSessionId: string | null;
}

export interface UnrealSessionManagerOptions {
  dataDir: string;
  nodes: UnrealGpuNode[];
  launcher?: UnrealProcessLauncher;
  readyProbe?: (node: UnrealGpuNode) => Promise<void>;
  startupTimeoutMs?: number;
  disconnectTimeoutMs?: number;
  sweepIntervalMs?: number;
}

export class UnrealSessionManager {
  private readonly nodes = new Map<string, NodeState>();
  private readonly sessions = new Map<string, InternalSession>();
  private readonly queue: string[] = [];
  private readonly launcher: UnrealProcessLauncher;
  private readonly readyProbe: (node: UnrealGpuNode) => Promise<void>;
  private readonly startupTimeoutMs: number;
  private readonly disconnectTimeoutMs: number;
  private readonly timer: NodeJS.Timeout;
  private readonly waiters = new Map<string, Set<() => void>>();

  constructor(private readonly options: UnrealSessionManagerOptions) {
    for (const node of options.nodes) {
      if (this.nodes.has(node.id)) throw new Error(`Duplicate Unreal GPU node: ${node.id}`);
      this.nodes.set(node.id, { config: node, activeSessionId: null });
    }
    this.launcher = options.launcher ?? new WindowsUnrealProcessLauncher();
    this.readyProbe = options.readyProbe ?? this.defaultReadyProbe;
    this.startupTimeoutMs = options.startupTimeoutMs ?? 60_000;
    this.disconnectTimeoutMs = options.disconnectTimeoutMs ?? 30_000;
    this.timer = setInterval(() => void this.sweep(), options.sweepIntervalMs ?? 5_000);
    this.timer.unref();
  }

  get nodeCount(): number {
    return this.nodes.size;
  }

  capacity(): { nodes: number; active: number; queued: number } {
    return {
      nodes: this.nodes.size,
      active: [...this.nodes.values()].filter((node) => node.activeSessionId !== null).length,
      queued: this.queue.length,
    };
  }

  async requestSession(input: {
    projectId: string;
    buildId: string;
    executablePath: string;
    probe?: boolean;
  }): Promise<{ session: UnrealPublicSession; controlToken: string }> {
    if (this.nodes.size === 0) {
      throw new EngineBuildError("NO_GPU_CAPACITY", "没有可用的 Unreal GPU 节点", "startup");
    }
    const now = new Date().toISOString();
    const session: InternalSession = {
      id: randomUUID(),
      token: randomUUID(),
      projectId: input.projectId,
      buildId: input.buildId,
      executablePath: input.executablePath,
      status: "queued",
      nodeId: null,
      playerUrl: null,
      createdAt: now,
      updatedAt: now,
      lastHeartbeat: Date.now(),
      probe: input.probe ?? false,
    };
    this.sessions.set(session.id, session);
    this.queue.push(session.id);
    this.pump();
    return { session: this.publicSession(session), controlToken: session.token };
  }

  getSession(sessionId: string, controlToken?: string): UnrealPublicSession {
    const session = this.sessions.get(sessionId);
    if (!session || (controlToken !== undefined && session.token !== controlToken)) {
      throw new EngineBuildError("SESSION_NOT_FOUND", "试玩会话不存在", "startup");
    }
    if (controlToken !== undefined && !session.probe && session.status !== "closed") {
      session.lastHeartbeat = Date.now();
    }
    return this.publicSession(session);
  }

  listSessions(): UnrealPublicSession[] {
    return [...this.sessions.values()].map((session) => this.publicSession(session));
  }

  async closeSession(sessionId: string, controlToken?: string): Promise<void> {
    const session = this.sessions.get(sessionId);
    if (!session || (controlToken !== undefined && session.token !== controlToken)) {
      throw new EngineBuildError("SESSION_NOT_FOUND", "试玩会话不存在", "startup");
    }
    if (session.status === "closed") return;
    session.status = "closed";
    session.updatedAt = new Date().toISOString();
    this.removeFromQueue(sessionId);
    await this.cleanup(session);
    this.notify(sessionId);
  }

  async probeBuild(input: { projectId: string; buildId: string; executablePath: string }): Promise<void> {
    const { session } = await this.requestSession({ ...input, probe: true });
    await new Promise<void>((resolve, reject) => {
      const check = () => {
        const current = this.sessions.get(session.id)!;
        if (current.status === "ready") {
          resolve();
          return;
        }
        if (current.status === "failed") {
          reject(
            new EngineBuildError(
              "STARTUP_CHECK_FAILED",
              current.error?.message ?? "Unreal 启动检查失败",
              "startup",
            ),
          );
          return;
        }
        this.waiters.set(session.id, (this.waiters.get(session.id) ?? new Set()).add(check));
      };
      check();
    });
    await this.closeSession(session.id);
  }

  async sweep(): Promise<void> {
    const now = Date.now();
    const expired = [...this.sessions.values()].filter(
      (session) =>
        !session.probe &&
        session.status !== "closed" &&
        session.status !== "failed" &&
        now - session.lastHeartbeat > this.disconnectTimeoutMs,
    );
    for (const session of expired) {
      session.error = { code: "SESSION_TIMEOUT", message: "会话断开超时，资源已回收" };
      await this.closeSession(session.id);
    }
  }

  async close(): Promise<void> {
    clearInterval(this.timer);
    const active = [...this.sessions.values()].filter((session) => session.status !== "closed");
    await Promise.all(active.map((session) => this.closeSession(session.id)));
  }

  private async defaultReadyProbe(node: UnrealGpuNode): Promise<void> {
    const response = await fetch(node.readyUrl, {
      cache: "no-store",
      signal: AbortSignal.timeout(5_000),
    });
    if (!response.ok) throw new Error(`ready probe returned ${response.status}`);
  }

  private publicSession(session: InternalSession): UnrealPublicSession {
    const queueIndex = this.queue.indexOf(session.id);
    return {
      id: session.id,
      projectId: session.projectId,
      buildId: session.buildId,
      nodeId: session.nodeId,
      status: session.status,
      queuePosition: queueIndex === -1 ? null : queueIndex + 1,
      playerUrl: session.playerUrl,
      createdAt: session.createdAt,
      updatedAt: session.updatedAt,
      error: session.error,
    };
  }

  private pump(): void {
    for (const node of this.nodes.values()) {
      if (node.activeSessionId !== null) continue;
      let session: InternalSession | undefined;
      while (this.queue.length > 0 && !session) {
        const candidate = this.sessions.get(this.queue.shift()!);
        if (candidate && candidate.status === "queued") session = candidate;
      }
      if (!session) continue;
      node.activeSessionId = session.id;
      session.nodeId = node.config.id;
      session.status = "starting";
      session.updatedAt = new Date().toISOString();
      void this.start(session, node);
    }
    for (const id of this.queue) this.notify(id);
  }

  private async start(session: InternalSession, node: NodeState): Promise<void> {
    const logDirectory = join(this.options.dataDir, "session-logs");
    try {
      await mkdir(logDirectory, { recursive: true });
      const logFile = join(logDirectory, `${session.id}.log`);
      appendFileSync(logFile, `Node ${node.config.id}\nExecutable ${session.executablePath}\n`);
      session.handle = await this.launcher.start({
        sessionId: session.id,
        node: node.config,
        executablePath: session.executablePath,
        logFile,
        onExit: (message) => void this.unexpectedExit(session.id, message),
      });
      await this.waitUntilReady(node.config, session);
      if (session.status === "closed") {
        await this.cleanup(session);
        return;
      }
      session.status = "ready";
      session.playerUrl = node.config.playerUrl;
      session.updatedAt = new Date().toISOString();
      this.notify(session.id);
    } catch (cause) {
      if (session.status === "closed") {
        await this.cleanup(session);
        return;
      }
      session.status = "failed";
      session.error = {
        code: "SESSION_START_FAILED",
        message: cause instanceof Error ? cause.message : String(cause),
      };
      session.updatedAt = new Date().toISOString();
      await this.cleanup(session);
      this.notify(session.id);
    }
  }

  private async waitUntilReady(node: UnrealGpuNode, session: InternalSession): Promise<void> {
    const deadline = Date.now() + this.startupTimeoutMs;
    let lastError: unknown;
    while (Date.now() < deadline && session.status !== "closed") {
      try {
        await this.readyProbe(node);
        return;
      } catch (error) {
        lastError = error;
        await new Promise((resolve) => setTimeout(resolve, 250));
      }
    }
    if (session.status === "closed") return;
    throw new Error(`Unreal 启动检查超时: ${lastError instanceof Error ? lastError.message : String(lastError)}`);
  }

  private async unexpectedExit(sessionId: string, message: string): Promise<void> {
    const session = this.sessions.get(sessionId);
    if (!session || session.status === "closed" || session.status === "failed") return;
    session.status = "failed";
    session.error = { code: "SESSION_PROCESS_EXITED", message };
    session.updatedAt = new Date().toISOString();
    await this.cleanup(session);
    this.notify(sessionId);
  }

  private async cleanup(session: InternalSession): Promise<void> {
    if (session.cleanup) return session.cleanup;
    session.cleanup = (async () => {
      const handle = session.handle;
      session.handle = undefined;
      await handle?.stop();
      if (session.nodeId) {
        const node = this.nodes.get(session.nodeId);
        if (node?.activeSessionId === session.id) node.activeSessionId = null;
      }
      this.pump();
    })();
    return session.cleanup;
  }

  private removeFromQueue(sessionId: string): void {
    const index = this.queue.indexOf(sessionId);
    if (index !== -1) this.queue.splice(index, 1);
  }

  private notify(sessionId: string): void {
    const callbacks = this.waiters.get(sessionId);
    if (!callbacks) return;
    this.waiters.delete(sessionId);
    for (const callback of callbacks) callback();
  }
}
