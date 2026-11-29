import { spawn, type ChildProcess } from "node:child_process";
import { appendFileSync } from "node:fs";
import { dirname } from "node:path";
import type {
  UnrealLaunchInput,
  UnrealProcessHandle,
  UnrealProcessLauncher,
} from "./session-types.js";

function launchProcess(
  command: string,
  args: string[],
  cwd: string,
  env: NodeJS.ProcessEnv,
  logFile: string,
): Promise<ChildProcess> {
  const child = spawn(command, args, {
    cwd,
    env,
    shell: false,
    windowsHide: true,
    stdio: ["ignore", "pipe", "pipe"],
  });
  child.stdout.on("data", (chunk: Buffer) => appendFileSync(logFile, chunk));
  child.stderr.on("data", (chunk: Buffer) => appendFileSync(logFile, chunk));
  return new Promise((resolve, reject) => {
    child.once("spawn", () => resolve(child));
    child.once("error", reject);
  });
}

async function stopProcess(child: ChildProcess): Promise<void> {
  if (child.exitCode !== null || child.signalCode !== null || !child.pid) return;
  if (process.platform === "win32") {
    await new Promise<void>((resolve) => {
      const killer = spawn("taskkill", ["/pid", String(child.pid), "/t", "/f"], {
        shell: false,
        windowsHide: true,
        stdio: "ignore",
      });
      const timer = setTimeout(() => {
        killer.kill();
        child.kill("SIGKILL");
        resolve();
      }, 5_000);
      killer.once("error", () => {
        clearTimeout(timer);
        child.kill("SIGKILL");
        resolve();
      });
      killer.once("exit", () => {
        clearTimeout(timer);
        resolve();
      });
    });
    return;
  }
  child.kill("SIGTERM");
}

export class WindowsUnrealProcessLauncher implements UnrealProcessLauncher {
  async start(input: UnrealLaunchInput): Promise<UnrealProcessHandle> {
    let stopping = false;
    const children: ChildProcess[] = [];
    try {
      if (input.node.signalling) {
        const signalling = input.node.signalling;
        const args = signalling.args.map((argument) => argument.replaceAll("{sessionId}", input.sessionId));
        const signallingProcess = await launchProcess(
          signalling.command,
          args,
          signalling.cwd ?? dirname(input.executablePath),
          { ...process.env, ...signalling.env },
          input.logFile,
        );
        children.push(signallingProcess);
        signallingProcess.once("exit", (code, signal) => {
          if (!stopping) input.onExit(`信令服务退出: code=${code ?? "none"}, signal=${signal ?? "none"}`);
        });
      }

      const game = await launchProcess(
        input.executablePath,
        [
          "-RenderOffScreen",
          "-unattended",
          "-stdout",
          "-FullStdOutLogOutput",
          `-PixelStreamingURL=${input.node.streamerUrl}`,
        ],
        dirname(input.executablePath),
        process.env,
        input.logFile,
      );
      children.push(game);
      game.once("exit", (code, signal) => {
        if (!stopping) input.onExit(`游戏进程退出: code=${code ?? "none"}, signal=${signal ?? "none"}`);
      });
    } catch (error) {
      stopping = true;
      await Promise.all(children.map(stopProcess));
      throw error;
    }

    return {
      stop: async () => {
        if (stopping) return;
        stopping = true;
        await Promise.all(children.map(stopProcess));
      },
    };
  }
}
