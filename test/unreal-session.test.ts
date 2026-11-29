import assert from "node:assert/strict";
import test from "node:test";
import { UnrealSessionManager } from "../src/unreal/session-manager.js";
import type {
  UnrealGpuNode,
  UnrealLaunchInput,
  UnrealProcessLauncher,
} from "../src/unreal/session-types.js";
import { tempDirectory } from "./helpers.js";

const node: UnrealGpuNode = {
  id: "gpu-1",
  playerUrl: "https://gpu-1.example.test/player",
  streamerUrl: "ws://127.0.0.1:9000",
  readyUrl: "http://127.0.0.1:8000/health",
};

class FakeLauncher implements UnrealProcessLauncher {
  starts: UnrealLaunchInput[] = [];
  stopped: string[] = [];
  async start(input: UnrealLaunchInput) {
    this.starts.push(input);
    return {
      stop: async () => {
        this.stopped.push(input.sessionId);
      },
    };
  }
}

async function waitFor(check: () => boolean): Promise<void> {
  for (let attempt = 0; attempt < 100; attempt += 1) {
    if (check()) return;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  assert.fail("condition was not met");
}

test("allocates one session per GPU node, advances the queue and reclaims on disconnect", async (t) => {
  const root = await tempDirectory(t);
  const launcher = new FakeLauncher();
  const manager = new UnrealSessionManager({
    dataDir: root,
    nodes: [node],
    launcher,
    readyProbe: async () => {},
    disconnectTimeoutMs: 35,
    sweepIntervalMs: 60_000,
  });
  t.after(() => manager.close());

  const first = await manager.requestSession({ projectId: "p", buildId: "b1", executablePath: "C:\\game\\Game.exe" });
  await waitFor(() => manager.getSession(first.session.id).status === "ready");
  const second = await manager.requestSession({ projectId: "p", buildId: "b1", executablePath: "C:\\game\\Game.exe" });
  assert.equal(manager.getSession(second.session.id).status, "queued");
  assert.equal(manager.getSession(second.session.id).queuePosition, 1);
  assert.equal(launcher.starts.length, 1);

  await manager.closeSession(first.session.id);
  await waitFor(() => manager.getSession(second.session.id).status === "ready");
  assert.equal(launcher.starts.length, 2);
  assert.deepEqual(launcher.stopped, [first.session.id]);
  assert.equal(manager.capacity().active, 1);

  await new Promise((resolve) => setTimeout(resolve, 50));
  await manager.sweep();
  const expired = manager.getSession(second.session.id);
  assert.equal(expired.status, "closed");
  assert.equal(expired.error?.code, "SESSION_TIMEOUT");
  assert.equal(manager.capacity().active, 0);
  assert.equal(launcher.stopped.length, 2);
});

test("frees a GPU node after process exit or failed startup probe", async (t) => {
  const root = await tempDirectory(t);
  const launcher = new FakeLauncher();
  const manager = new UnrealSessionManager({
    dataDir: root,
    nodes: [node],
    launcher,
    readyProbe: async () => {},
    sweepIntervalMs: 60_000,
  });
  t.after(() => manager.close());
  const session = await manager.requestSession({ projectId: "p", buildId: "b", executablePath: "C:\\game\\Game.exe" });
  await waitFor(() => manager.getSession(session.session.id).status === "ready");
  launcher.starts[0].onExit("game crashed");
  await waitFor(() => manager.getSession(session.session.id).status === "failed");
  assert.equal(manager.getSession(session.session.id).error?.code, "SESSION_PROCESS_EXITED");
  assert.equal(manager.capacity().active, 0);

  const failingRoot = await tempDirectory(t);
  const failing = new UnrealSessionManager({
    dataDir: failingRoot,
    nodes: [node],
    launcher: new FakeLauncher(),
    readyProbe: async () => { throw new Error("not ready"); },
    startupTimeoutMs: 20,
    sweepIntervalMs: 60_000,
  });
  t.after(() => failing.close());
  await assert.rejects(
    failing.probeBuild({ projectId: "p", buildId: "b", executablePath: "C:\\game\\Game.exe" }),
    (error: { code?: string; stage?: string }) =>
      error.code === "STARTUP_CHECK_FAILED" && error.stage === "startup",
  );
  assert.equal(failing.capacity().active, 0);
});
