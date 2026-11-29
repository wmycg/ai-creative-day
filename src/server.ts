import Fastify, { type FastifyReply, type FastifyRequest } from "fastify";
import multipart from "@fastify/multipart";
import fastifyStatic from "@fastify/static";
import { randomUUID, timingSafeEqual } from "node:crypto";
import { createWriteStream } from "node:fs";
import { mkdir, rm } from "node:fs/promises";
import { join, resolve } from "node:path";
import { pipeline } from "node:stream/promises";
import { pathToFileURL } from "node:url";
import { renderAdminPage } from "./admin-page.js";
import { detectArchiveEngine } from "./build/detect.js";
import { EngineBuildService } from "./build/service.js";
import {
  EngineBuildError,
  type EngineBuildAdapter,
  type EngineBuildRecord,
  type EngineKind,
  type EngineProjectRecord,
  type RuntimeKind,
} from "@ai-creative-day/engine-sdk";
import { GodotBuildService } from "./godot/service.js";
import {
  SUPPORTED_GODOT_VERSION,
  GodotBuildError,
  type GodotBuildAdapter,
  type GodotBuildRecord,
  type GodotProjectRecord,
} from "./godot/types.js";
import { UnityWebBuilder, verifyUnityWebArtifacts } from "./unity/builder.js";
import { SUPPORTED_UNITY_VERSION, UnityProjectInspector } from "./unity/project.js";
import { UnrealWin64Builder, verifyUnrealWin64Artifacts } from "./unreal/builder.js";
import { renderUnrealPlayer } from "./unreal/player-page.js";
import { SUPPORTED_UNREAL_VERSION, UnrealProjectInspector } from "./unreal/project.js";
import { UnrealSessionManager } from "./unreal/session-manager.js";
import type {
  UnrealGpuNode,
  UnrealProcessLauncher,
} from "./unreal/session-types.js";

export interface ServerOptions {
  dataDir: string;
  adminToken: string;
  gameOrigin?: string;
  maxUploadBytes?: number;
  exporter?: GodotBuildAdapter;
  unityAdapter?: EngineBuildAdapter;
  unrealAdapter?: EngineBuildAdapter;
  unrealNodes?: UnrealGpuNode[];
  unrealLauncher?: UnrealProcessLauncher;
  unrealReadyProbe?: (node: UnrealGpuNode) => Promise<void>;
  unrealSessionManager?: UnrealSessionManager;
  logger?: boolean;
}

interface ProjectLike {
  id: string;
  name: string;
  createdAt: string;
  currentBuildId: string | null;
  latestBuildId: string | null;
}

interface BuildLike {
  id: string;
  projectId: string;
  engine: EngineKind;
  engineVersion: string;
  sourceFilename: string;
  status: string;
  stage: string;
  createdAt: string;
  startedAt?: string;
  finishedAt?: string;
  error?: { code: string; message: string };
  entrypoint?: string;
  runtime?: RuntimeKind;
}

interface EnqueueInput {
  temporaryArchivePath: string;
  originalFilename: string;
  projectId?: string;
}

function isAuthorized(request: FastifyRequest, token: string): boolean {
  const authorization = request.headers.authorization;
  if (!authorization?.startsWith("Bearer ")) return false;
  const supplied = Buffer.from(authorization.slice("Bearer ".length));
  const expected = Buffer.from(token);
  return supplied.length === expected.length && timingSafeEqual(supplied, expected);
}

function projectView(project: ProjectLike, engine: EngineKind, gameOrigin?: string) {
  const path = `/play/${engine}/${project.id}`;
  return { ...project, engine, playUrl: gameOrigin ? new URL(path, gameOrigin).toString() : path };
}

function buildView(build: BuildLike, engine: EngineKind) {
  return { ...build, engine, logUrl: `/admin/api/builds/${engine}/${build.id}/log` };
}

function engineFromString(value: string): EngineKind {
  if (value === "godot" || value === "unity" || value === "unreal") return value;
  throw new EngineBuildError("ENGINE_NOT_FOUND", "未知引擎", "validation");
}

function sessionToken(request: FastifyRequest): string {
  const token = request.headers["x-session-token"];
  if (typeof token !== "string" || !token) {
    throw new EngineBuildError("SESSION_AUTH_REQUIRED", "缺少会话控制令牌", "startup");
  }
  return token;
}

export async function createServer(options: ServerOptions) {
  if (!options.adminToken) throw new Error("ADMIN_TOKEN 不能为空");
  const app = Fastify({ logger: options.logger ?? true });
  const godot = new GodotBuildService({ dataDir: options.dataDir, exporter: options.exporter });
  const unity = new EngineBuildService({
    engine: "unity",
    engineVersion: SUPPORTED_UNITY_VERSION,
    dataDir: join(options.dataDir, "unity"),
    adapter: options.unityAdapter ?? new UnityWebBuilder(),
    inspector: new UnityProjectInspector(),
    verifyArtifacts: verifyUnityWebArtifacts,
  });
  const sessions =
    options.unrealSessionManager ??
    new UnrealSessionManager({
      dataDir: join(options.dataDir, "unreal"),
      nodes: options.unrealNodes ?? [],
      launcher: options.unrealLauncher,
      readyProbe: options.unrealReadyProbe,
    });
  const unreal = new EngineBuildService({
    engine: "unreal",
    engineVersion: SUPPORTED_UNREAL_VERSION,
    dataDir: join(options.dataDir, "unreal"),
    adapter: options.unrealAdapter ?? new UnrealWin64Builder(),
    inspector: new UnrealProjectInspector(),
    verifyArtifacts: (artifactDir, result) => verifyUnrealWin64Artifacts(artifactDir, result.entrypoint),
    startupCheck: (input) =>
      sessions.probeBuild({
        projectId: input.projectId,
        buildId: input.buildId,
        executablePath: join(input.releaseDir, ...input.entrypoint.split("/")),
      }),
  });
  await Promise.all([godot.init(), unity.init(), unreal.init()]);
  app.addHook("onClose", async () => {
    await sessions.close();
  });

  await app.register(multipart, {
    limits: { files: 1, fileSize: options.maxUploadBytes ?? 20 * 1024 * 1024 * 1024 },
  });
  const staticOptions = {
    index: false,
    dotfiles: "deny",
    preCompressed: true,
    cacheControl: true,
    maxAge: "365d",
    immutable: true,
    setHeaders(response: FastifyReply, filePath: string) {
      response.header("X-Content-Type-Options", "nosniff");
      if (/\.wasm(?:\.gz|\.br)?$/.test(filePath)) response.header("Content-Type", "application/wasm");
    },
  } as const;
  await app.register(fastifyStatic, {
    ...staticOptions,
    root: godot.releasesRoot,
    prefix: "/games/godot/",
  });
  await app.register(fastifyStatic, {
    ...staticOptions,
    root: unity.releasesRoot,
    prefix: "/games/unity/",
    decorateReply: false,
  });

  const enqueue = async (engine: EngineKind, input: EnqueueInput) => {
    if (engine === "godot") return godot.enqueueArchive(input);
    if (engine === "unity") return unity.enqueueArchive(input);
    return unreal.enqueueArchive(input);
  };
  const getProject = (engine: EngineKind, projectId: string): ProjectLike =>
    engine === "godot" ? godot.getProject(projectId) : engine === "unity" ? unity.getProject(projectId) : unreal.getProject(projectId);
  const getBuild = (engine: EngineKind, buildId: string): BuildLike =>
    engine === "godot" ? godot.getBuild(buildId) : engine === "unity" ? unity.getBuild(buildId) : unreal.getBuild(buildId);
  const listBuilds = (engine: EngineKind, projectId: string): BuildLike[] =>
    engine === "godot" ? godot.listBuilds(projectId) : engine === "unity" ? unity.listBuilds(projectId) : unreal.listBuilds(projectId);
  const readBuildLog = (engine: EngineKind, buildId: string): Promise<string> =>
    engine === "godot" ? godot.readBuildLog(buildId) : engine === "unity" ? unity.readBuildLog(buildId) : unreal.readBuildLog(buildId);

  const upload = async (
    request: FastifyRequest,
    reply: FastifyReply,
    handler: (temporaryArchivePath: string, originalFilename: string) => Promise<{
      project: ProjectLike;
      build: BuildLike;
    }>,
  ) => {
    const file = await request.file();
    if (!file) {
      return reply.code(400).send({ code: "FILE_REQUIRED", message: "请上传 file 字段中的 ZIP 文件" });
    }
    const incomingRoot = join(options.dataDir, "incoming");
    await mkdir(incomingRoot, { recursive: true });
    const temporaryArchivePath = join(incomingRoot, `${randomUUID()}.zip`);
    try {
      await pipeline(file.file, createWriteStream(temporaryArchivePath, { flags: "wx" }));
      if (file.file.truncated) {
        return reply.code(413).send({ code: "UPLOAD_TOO_LARGE", message: "工程 ZIP 超过大小限制" });
      }
      const result = await handler(temporaryArchivePath, file.filename);
      const engine = result.build.engine;
      return reply.code(202).send({
        project: projectView(result.project, engine, options.gameOrigin),
        build: buildView(result.build, engine),
      });
    } finally {
      await rm(temporaryArchivePath, { force: true });
    }
  };

  app.get("/admin", async (_request, reply) =>
    reply.type("text/html; charset=utf-8").header("Cache-Control", "no-store").send(renderAdminPage()),
  );

  app.get("/health", async () => ({
    ok: true,
    engines: {
      godot: SUPPORTED_GODOT_VERSION,
      unity: SUPPORTED_UNITY_VERSION,
      unreal: SUPPORTED_UNREAL_VERSION,
    },
    unrealCapacity: sessions.capacity(),
  }));

  app.get("/play/godot/:projectId", async (request, reply) => {
    const { projectId } = request.params as { projectId: string };
    const release = godot.getCurrentRelease(projectId);
    if (!release) return reply.code(404).send({ code: "NO_PLAYABLE_BUILD", message: "该工程尚无可试玩版本" });
    const path = `/games/godot/${release.project.id}/${release.build.id}/${release.build.entrypoint}`;
    const location = options.gameOrigin ? new URL(path, options.gameOrigin).toString() : path;
    return reply.code(302).header("Cache-Control", "no-store").header("Location", location).send();
  });

  app.get("/play/unity/:projectId", async (request, reply) => {
    const { projectId } = request.params as { projectId: string };
    const release = unity.getCurrentRelease(projectId);
    if (!release) return reply.code(404).send({ code: "NO_PLAYABLE_BUILD", message: "该工程尚无可试玩版本" });
    const path = `/games/unity/${release.project.id}/${release.build.id}/${release.build.entrypoint}`;
    const location = options.gameOrigin ? new URL(path, options.gameOrigin).toString() : path;
    return reply.code(302).header("Cache-Control", "no-store").header("Location", location).send();
  });

  app.get("/play/unreal/:projectId", async (request, reply) => {
    const { projectId } = request.params as { projectId: string };
    if (!unreal.getCurrentRelease(projectId)) {
      return reply.code(404).send({ code: "NO_PLAYABLE_BUILD", message: "该工程尚无可试玩版本" });
    }
    return reply
      .header("Cache-Control", "no-store")
      .type("text/html; charset=utf-8")
      .send(renderUnrealPlayer(projectId));
  });

  app.post("/api/unreal/projects/:projectId/sessions", async (request, reply) => {
    const { projectId } = request.params as { projectId: string };
    const release = unreal.getCurrentRelease(projectId);
    if (!release || !release.build.entrypoint) {
      return reply.code(404).send({ code: "NO_PLAYABLE_BUILD", message: "该工程尚无可试玩版本" });
    }
    const result = await sessions.requestSession({
      projectId,
      buildId: release.build.id,
      executablePath: join(release.releaseDir, ...release.build.entrypoint.split("/")),
    });
    return reply.code(result.session.status === "queued" ? 202 : 201).send(result);
  });
  app.get("/api/unreal/sessions/:sessionId", async (request) => {
    const { sessionId } = request.params as { sessionId: string };
    return sessions.getSession(sessionId, sessionToken(request));
  });
  app.post("/api/unreal/sessions/:sessionId/heartbeat", async (request) => {
    const { sessionId } = request.params as { sessionId: string };
    return sessions.getSession(sessionId, sessionToken(request));
  });
  app.delete("/api/unreal/sessions/:sessionId", async (request, reply) => {
    const { sessionId } = request.params as { sessionId: string };
    await sessions.closeSession(sessionId, sessionToken(request));
    return reply.code(204).send();
  });
  app.get("/api/unreal/capacity", async () => sessions.capacity());

  app.setErrorHandler((error, request, reply) => {
    if (error instanceof GodotBuildError || error instanceof EngineBuildError) {
      const notFound = ["PROJECT_NOT_FOUND", "BUILD_NOT_FOUND", "SESSION_NOT_FOUND", "ENGINE_NOT_FOUND"].includes(error.code);
      const unauthorized = error.code === "SESSION_AUTH_REQUIRED";
      const unavailable = error.code === "NO_GPU_CAPACITY";
      return reply.code(unauthorized ? 401 : notFound ? 404 : unavailable ? 503 : 400).send({
        code: error.code,
        message: error.message,
        stage: error.stage,
      });
    }
    if ((error as { code?: string }).code === "FST_REQ_FILE_TOO_LARGE") {
      return reply.code(413).send({ code: "UPLOAD_TOO_LARGE", message: "工程 ZIP 超过大小限制" });
    }
    if ((error as { code?: string }).code === "FST_INVALID_MULTIPART_CONTENT_TYPE") {
      return reply.code(400).send({ code: "MULTIPART_REQUIRED", message: "请使用 multipart/form-data 上传" });
    }
    request.log.error(error);
    return reply.code(500).send({ code: "INTERNAL_ERROR", message: "服务器内部错误" });
  });

  await app.register(async (admin) => {
    admin.addHook("onRequest", async (request, reply) => {
      if (!isAuthorized(request, options.adminToken)) {
        return reply.code(401).send({ code: "UNAUTHORIZED", message: "需要管理员授权" });
      }
    });

    admin.post("/projects", async (request, reply) =>
      upload(request, reply, async (temporaryArchivePath, originalFilename) => {
        const engine = await detectArchiveEngine(temporaryArchivePath);
        return enqueue(engine, { temporaryArchivePath, originalFilename });
      }),
    );
    admin.post("/projects/:engine/:projectId/builds", async (request, reply) => {
      const params = request.params as { engine: string; projectId: string };
      const expected = engineFromString(params.engine);
      return upload(request, reply, async (temporaryArchivePath, originalFilename) => {
        const detected = await detectArchiveEngine(temporaryArchivePath);
        if (detected !== expected) {
          throw new EngineBuildError(
            "ENGINE_MISMATCH",
            `归档识别为 ${detected}，不能作为 ${expected} 的新版本`,
            "validation",
          );
        }
        return enqueue(expected, {
          temporaryArchivePath,
          originalFilename,
          projectId: params.projectId,
        });
      });
    });
    admin.get("/projects", async () => ({
      projects: [
        ...godot.listProjects().map((project) => projectView(project, "godot", options.gameOrigin)),
        ...unity.listProjects().map((project) => projectView(project, "unity", options.gameOrigin)),
        ...unreal.listProjects().map((project) => projectView(project, "unreal", options.gameOrigin)),
      ],
    }));
    admin.get("/projects/:engine/:projectId", async (request) => {
      const params = request.params as { engine: string; projectId: string };
      const engine = engineFromString(params.engine);
      return {
        project: projectView(getProject(engine, params.projectId), engine, options.gameOrigin),
        builds: listBuilds(engine, params.projectId).map((build) => buildView(build, engine)),
      };
    });
    admin.get("/builds/:engine/:buildId", async (request) => {
      const params = request.params as { engine: string; buildId: string };
      const engine = engineFromString(params.engine);
      return buildView(getBuild(engine, params.buildId), engine);
    });
    admin.get("/builds/:engine/:buildId/log", async (request, reply) => {
      const params = request.params as { engine: string; buildId: string };
      const log = await readBuildLog(engineFromString(params.engine), params.buildId);
      return reply.type("text/plain; charset=utf-8").send(log);
    });
    admin.get("/unreal/sessions", async () => ({
      sessions: sessions.listSessions(),
      capacity: sessions.capacity(),
    }));
    admin.delete("/unreal/sessions/:sessionId", async (request, reply) => {
      const { sessionId } = request.params as { sessionId: string };
      await sessions.closeSession(sessionId);
      return reply.code(204).send();
    });

    admin.post("/godot/projects", async (request, reply) =>
      upload(request, reply, (temporaryArchivePath, originalFilename) =>
        godot.enqueueArchive({ temporaryArchivePath, originalFilename }),
      ),
    );
    admin.post("/godot/projects/:projectId/builds", async (request, reply) => {
      const { projectId } = request.params as { projectId: string };
      return upload(request, reply, (temporaryArchivePath, originalFilename) =>
        godot.enqueueArchive({ temporaryArchivePath, originalFilename, projectId }),
      );
    });
    admin.get("/godot/projects", async () => ({
      projects: godot.listProjects().map((project) => projectView(project, "godot", options.gameOrigin)),
    }));
    admin.get("/godot/projects/:projectId", async (request) => {
      const { projectId } = request.params as { projectId: string };
      return {
        project: projectView(godot.getProject(projectId), "godot", options.gameOrigin),
        builds: godot.listBuilds(projectId).map((build) => buildView(build, "godot")),
      };
    });
    admin.get("/godot/builds/:buildId", async (request) => {
      const { buildId } = request.params as { buildId: string };
      return buildView(godot.getBuild(buildId), "godot");
    });
    admin.get("/godot/builds/:buildId/log", async (request, reply) => {
      const { buildId } = request.params as { buildId: string };
      const log = await godot.readBuildLog(buildId);
      return reply.type("text/plain; charset=utf-8").send(log);
    });
  }, { prefix: "/admin/api" });

  return app;
}

function configuredGpuNodes(): UnrealGpuNode[] {
  const raw = process.env.UNREAL_GPU_NODES_JSON;
  if (!raw) return [];
  const nodes = JSON.parse(raw) as UnrealGpuNode[];
  if (!Array.isArray(nodes)) throw new Error("UNREAL_GPU_NODES_JSON 必须是数组");
  return nodes;
}

async function start(): Promise<void> {
  const adminToken = process.env.ADMIN_TOKEN;
  if (!adminToken) throw new Error("启动前必须设置 ADMIN_TOKEN");
  const app = await createServer({
    dataDir: resolve(process.env.DATA_DIR ?? "data"),
    adminToken,
    gameOrigin: process.env.GAME_ORIGIN,
    unrealNodes: configuredGpuNodes(),
    logger: true,
  });
  await app.listen({ port: Number(process.env.PORT ?? 3000), host: process.env.HOST ?? "0.0.0.0" });
}

const entrypoint = process.argv[1] ? pathToFileURL(resolve(process.argv[1])).href : "";
if (import.meta.url === entrypoint) {
  start().catch((error) => {
    console.error(error);
    process.exitCode = 1;
  });
}
