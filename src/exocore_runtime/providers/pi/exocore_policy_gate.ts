/**
 * Pure Node-only policy gate, logical path alias resolver, and ephemeral
 * mailbox consumer for ExoCore's Pi extension (Issue #153).
 *
 * Kept free of external package imports so it runs identically inside Pi's
 * extension loader and in standalone Node test harnesses.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

export interface PathAliasRoot {
  alias: "personal" | "agora" | "project";
  root: string;
}

export interface RuntimeToolPolicyJson {
  agent_type: "g045" | "standard";
  read_roots: PathAliasRoot[];
  write_roots: PathAliasRoot[];
  allow_bash: boolean;
  allow_edit: boolean;
  allow_write_overwrite: boolean;
  allow_append: boolean;
}

export interface ActiveTurnReadRoots {
  turn_attachments?: string;
  turn_inspections?: string;
}

export type GatePathTool = "read" | "grep" | "find" | "ls" | "write" | "append";

export interface PathGateDecision {
  ok: boolean;
  resolvedPath?: string;
  logicalPath?: string;
  alias?: string;
  realRoot?: string;
  reason?: string;
}

export interface ToolCallGateOutcome {
  block: boolean;
  reason?: string;
  rewrittenPath?: string;
  logicalPath?: string;
  realRoot?: string;
}

const DIR_ALLOWED_TOOLS = new Set<string>(["grep", "find", "ls"]);
const WRITE_TOOLS = new Set<string>(["write", "append"]);
const PATH_TOOLS = new Set<string>(["read", "grep", "find", "ls", "write", "append"]);
const ALWAYS_FORBIDDEN_STANDARD_TOOLS = new Set<string>(["bash", "powershell", "edit"]);
const ALLOWED_STANDARD_STATIC_TOOLS = new Set<string>([
  "read",
  "grep",
  "find",
  "ls",
  "write",
  "append",
  "tool_search",
  "web_search",
]);
const EXOCORE_MCP_TOOL_PATTERN = /^mcp__exocore_memory__[a-z][a-z0-9_]{0,99}$/;

function isWindows(): boolean {
  return process.platform === "win32";
}

function normalizeForPrefixCompare(absPath: string): string {
  const normalized = path.resolve(absPath);
  return isWindows() ? normalized.toLowerCase() : normalized;
}

export function isWithinRealRoot(candidateReal: string, realRoot: string): boolean {
  const normCandidate = normalizeForPrefixCompare(candidateReal);
  const normRoot = normalizeForPrefixCompare(realRoot);
  if (normCandidate === normRoot) {
    return true;
  }
  const prefix = normRoot.endsWith(path.sep) ? normRoot : normRoot + path.sep;
  return normCandidate.startsWith(prefix);
}

export function safeLstat(target: string): fs.Stats | null {
  try {
    return fs.lstatSync(target);
  } catch (err: unknown) {
    const code = (err as NodeJS.ErrnoException)?.code;
    if (code === "ENOENT" || code === "ENOTDIR") {
      return null;
    }
    throw err;
  }
}

export function loadJsonFile<T>(filePath: string): T {
  const raw = fs.readFileSync(filePath, "utf8");
  return JSON.parse(raw) as T;
}

export function loadActiveTurnReadRoots(filePath: string | undefined): ActiveTurnReadRoots {
  if (!filePath) {
    return {};
  }
  try {
    if (!fs.existsSync(filePath)) {
      return {};
    }
    const parsed = loadJsonFile<Record<string, unknown>>(filePath);
    if (!parsed || typeof parsed !== "object") {
      return {};
    }
    const result: ActiveTurnReadRoots = {};
    if (typeof parsed.turn_attachments === "string" && parsed.turn_attachments.length > 0) {
      result.turn_attachments = parsed.turn_attachments;
    }
    if (typeof parsed.turn_inspections === "string" && parsed.turn_inspections.length > 0) {
      result.turn_inspections = parsed.turn_inspections;
    }
    return result;
  } catch {
    return {};
  }
}

function formatAllowedAliases(
  policy: RuntimeToolPolicyJson,
  mode: "read" | "write",
  activeTurnRoots: ActiveTurnReadRoots = {},
): string {
  const entries = mode === "write" ? policy.write_roots : policy.read_roots;
  const aliases = entries.map((entry) => `${entry.alias}/`);
  if (mode === "read") {
    if (activeTurnRoots.turn_attachments) {
      aliases.push("turn_attachments/");
    }
    if (activeTurnRoots.turn_inspections) {
      aliases.push("turn_inspections/");
    }
  }
  return aliases.length > 0 ? aliases.join(", ") : "(none)";
}

export function resolveStandardPath(
  rawInputPath: unknown,
  toolName: GatePathTool,
  policy: RuntimeToolPolicyJson,
  activeTurnRoots: ActiveTurnReadRoots = {},
): PathGateDecision {
  const mode: "read" | "write" = WRITE_TOOLS.has(toolName) ? "write" : "read";
  const allowedList = formatAllowedAliases(policy, mode, activeTurnRoots);

  if (typeof rawInputPath !== "string" || rawInputPath.trim().length === 0) {
    return {
      ok: false,
      reason: `Tool '${toolName}' requires an explicit logical path using one of: ${allowedList}.`,
    };
  }

  const raw = rawInputPath.trim();
  if (raw.includes("\0")) {
    return {
      ok: false,
      reason: `Invalid path for '${toolName}': null bytes are not allowed.`,
    };
  }
  if (
    /^[A-Za-z]:/.test(raw) ||
    raw.startsWith("\\\\") ||
    raw.startsWith("//") ||
    raw.startsWith("/") ||
    raw.startsWith("~")
  ) {
    return {
      ok: false,
      reason: `Absolute or home paths are forbidden for '${toolName}'. Use a logical alias (${allowedList}).`,
    };
  }

  const normalized = raw.replace(/\\/g, "/");
  const slashIdx = normalized.indexOf("/");
  const alias = slashIdx === -1 ? normalized : normalized.slice(0, slashIdx);
  const relPart = slashIdx === -1 ? "" : normalized.slice(slashIdx + 1);

  if (!/^[a-z_]+$/.test(alias)) {
    return {
      ok: false,
      reason: `Unknown or invalid path alias '${alias}' for '${toolName}'. Aliases are strictly lowercase: ${allowedList}.`,
    };
  }

  const rootMap = new Map<string, string>();
  if (mode === "read") {
    for (const entry of policy.read_roots) {
      rootMap.set(entry.alias, entry.root);
    }
    if (activeTurnRoots.turn_attachments) {
      rootMap.set("turn_attachments", activeTurnRoots.turn_attachments);
    }
    if (activeTurnRoots.turn_inspections) {
      rootMap.set("turn_inspections", activeTurnRoots.turn_inspections);
    }
  } else {
    for (const entry of policy.write_roots) {
      rootMap.set(entry.alias, entry.root);
    }
  }

  const configuredRoot = rootMap.get(alias);
  if (!configuredRoot) {
    return {
      ok: false,
      reason: `Alias '${alias}/' is not permitted for '${toolName}'. Allowed aliases: ${allowedList}.`,
    };
  }

  // Strip trailing slashes on relPart; NEVER strip the alias prefix twice.
  const trimmedRel = relPart.replace(/\/+$/, "");
  const segments = trimmedRel.length === 0 ? [] : trimmedRel.split("/");
  for (const seg of segments) {
    if (
      seg.length === 0 ||
      seg === "." ||
      seg === ".." ||
      seg.includes(":") ||
      seg.includes("\0")
    ) {
      return {
        ok: false,
        reason: `Path under '${alias}/' contains a forbidden segment ('..', '.', empty, or ':').`,
      };
    }
  }

  if (segments.length === 0 && !DIR_ALLOWED_TOOLS.has(toolName)) {
    return {
      ok: false,
      reason: `Tool '${toolName}' requires a file path inside '${alias}/', not the root directory itself.`,
    };
  }

  let realRoot: string;
  try {
    realRoot = fs.realpathSync.native(configuredRoot);
  } catch {
    return {
      ok: false,
      reason: `Logical root '${alias}/' is currently unavailable.`,
    };
  }

  const rootStat = safeLstat(realRoot);
  if (!rootStat || !rootStat.isDirectory()) {
    return {
      ok: false,
      reason: `Logical root '${alias}/' is not an accessible directory.`,
    };
  }

  const logicalPath = segments.length > 0 ? `${alias}/${segments.join("/")}` : `${alias}/`;

  // Walk every component from realRoot downward so symlinks, Windows NTFS
  // junctions, and dangling symlinks cannot escape realRoot.
  let current = realRoot;
  let existingPrefixEnd = -1;
  for (let i = 0; i < segments.length; i++) {
    current = path.join(current, segments[i]);
    let st: fs.Stats | null;
    try {
      st = safeLstat(current);
    } catch {
      return {
        ok: false,
        reason: `Path '${logicalPath}' cannot be inspected safely.`,
      };
    }
    if (st === null) {
      break;
    }
    existingPrefixEnd = i;
    let realCurrent: string;
    try {
      realCurrent = fs.realpathSync.native(current);
    } catch {
      return {
        ok: false,
        reason: `Path '${logicalPath}' traverses a broken or disallowed link.`,
      };
    }
    if (!isWithinRealRoot(realCurrent, realRoot)) {
      return {
        ok: false,
        reason: `Path '${logicalPath}' escapes the allowed '${alias}/' boundary.`,
      };
    }
  }

  const finalCandidate = segments.length > 0 ? path.join(realRoot, ...segments) : realRoot;
  if (!isWithinRealRoot(finalCandidate, realRoot)) {
    return {
      ok: false,
      reason: `Path '${logicalPath}' escapes the allowed '${alias}/' boundary.`,
    };
  }

  const targetStat = safeLstat(finalCandidate);

  if (toolName === "write") {
    if (!policy.allow_write_overwrite && targetStat !== null) {
      return {
        ok: false,
        reason: `Cannot overwrite existing file at '${logicalPath}'. 'write' only creates new files in '${alias}/'; use 'append' to add content.`,
      };
    }
  } else if (toolName === "append") {
    const parentDir = path.dirname(finalCandidate);
    const parentStat = safeLstat(parentDir);
    if (!parentStat || !parentStat.isDirectory()) {
      return {
        ok: false,
        reason: `Cannot append to '${logicalPath}': parent directory does not exist.`,
      };
    }
    let realParent: string;
    try {
      realParent = fs.realpathSync.native(parentDir);
    } catch {
      return {
        ok: false,
        reason: `Cannot append to '${logicalPath}': parent directory is invalid.`,
      };
    }
    if (!isWithinRealRoot(realParent, realRoot)) {
      return {
        ok: false,
        reason: `Cannot append to '${logicalPath}': parent directory escapes '${alias}/'.`,
      };
    }
    if (targetStat !== null) {
      if (targetStat.isSymbolicLink() || !targetStat.isFile()) {
        return {
          ok: false,
          reason: `Cannot append to '${logicalPath}': target is not a regular file.`,
        };
      }
      let realTarget: string;
      try {
        realTarget = fs.realpathSync.native(finalCandidate);
      } catch {
        return {
          ok: false,
          reason: `Cannot append to '${logicalPath}': target is a broken link.`,
        };
      }
      if (!isWithinRealRoot(realTarget, realRoot)) {
        return {
          ok: false,
          reason: `Cannot append to '${logicalPath}': target escapes '${alias}/'.`,
        };
      }
    }
  } else if (toolName === "read") {
    if (targetStat !== null && targetStat.isDirectory()) {
      return {
        ok: false,
        reason: `Cannot read directory '${logicalPath}'; use 'ls', 'find', or 'grep'.`,
      };
    }
    if (existingPrefixEnd === segments.length - 1 && targetStat !== null) {
      try {
        const realTarget = fs.realpathSync.native(finalCandidate);
        if (!isWithinRealRoot(realTarget, realRoot)) {
          return {
            ok: false,
            reason: `Path '${logicalPath}' escapes the allowed '${alias}/' boundary.`,
          };
        }
      } catch {
        return {
          ok: false,
          reason: `Path '${logicalPath}' traverses a broken or disallowed link.`,
        };
      }
    }
  }

  return {
    ok: true,
    resolvedPath: finalCandidate,
    logicalPath,
    alias,
    realRoot,
  };
}

export function buildStandardScopeSection(policy: RuntimeToolPolicyJson): string {
  const readAliases = policy.read_roots.map((r) => `\`${r.alias}/<relative_path>\``);
  const writeAliases = policy.write_roots.map((r) => `\`${r.alias}/<relative_path>\``);
  const lines = [
    "## Workspace File Scopes (Logical Aliases)",
    "",
    "All file tool calls (`read`, `grep`, `find`, `ls`, `write`, `append`) MUST use explicit lowercase logical aliases instead of absolute paths:",
    `- Read-only aliases: ${readAliases.join(", ")}`,
    "- Per-turn read-only aliases (when files are attached or inspected in this turn): `turn_attachments/<file>`, `turn_inspections/<file>`",
    writeAliases.length > 0
      ? `- Write / append aliases: ${writeAliases.join(", ")} ONLY`
      : "- Write / append aliases: none",
    "",
    "Rules:",
    "- Never pass absolute paths, drive letters, `~`, or `..` segments; never omit `path` on `grep`/`find`/`ls`.",
    "- `write` creates NEW files only; overwriting an existing file is blocked.",
    policy.allow_append
      ? "- `append` appends UTF-8 text to a file under `agora/` whose parent directory already exists."
      : "- `append` is disabled.",
    "- `bash` and `edit` are disabled for this agent tier.",
  ];
  return lines.join("\n");
}

export function evaluateStandardToolCall(
  toolName: string,
  input: Record<string, unknown> | undefined,
  policy: RuntimeToolPolicyJson,
  activeTurnRoots: ActiveTurnReadRoots = {},
): ToolCallGateOutcome {
  if (ALWAYS_FORBIDDEN_STANDARD_TOOLS.has(toolName)) {
    return {
      block: true,
      reason: `Tool '${toolName}' is forbidden for standard-tier agents.`,
    };
  }
  if (toolName === "append" && !policy.allow_append) {
    return {
      block: true,
      reason: "Tool 'append' is not enabled for this generation.",
    };
  }
  const isAllowedStatic = ALLOWED_STANDARD_STATIC_TOOLS.has(toolName);
  const isAllowedMcp = EXOCORE_MCP_TOOL_PATTERN.test(toolName);
  if (!isAllowedStatic && !isAllowedMcp) {
    return {
      block: true,
      reason: `Tool '${toolName}' is not permitted for standard-tier agents.`,
    };
  }
  if (!PATH_TOOLS.has(toolName)) {
    return { block: false };
  }
  const obj = input && typeof input === "object" ? input : {};
  if ("scope" in obj && obj.scope !== undefined) {
    return {
      block: true,
      reason: `Tool '${toolName}' does not accept a 'scope' parameter; prefix 'path' with a logical alias instead.`,
    };
  }
  const decision = resolveStandardPath(
    obj.path,
    toolName as GatePathTool,
    policy,
    activeTurnRoots,
  );
  if (!decision.ok || !decision.resolvedPath) {
    return {
      block: true,
      reason: decision.reason ?? `Access denied for '${toolName}'.`,
    };
  }
  return {
    block: false,
    rewrittenPath: decision.resolvedPath,
    logicalPath: decision.logicalPath,
    realRoot: decision.realRoot,
  };
}

export function executeControlledAppend(
  targetPath: string,
  displayLabel: string,
  content: string,
): { bytesWritten: number; text: string } {
  const parentDir = path.dirname(targetPath);
  const parentStat = safeLstat(parentDir);
  if (!parentStat || !parentStat.isDirectory()) {
    throw new Error(`Cannot append to '${displayLabel}': parent directory does not exist.`);
  }
  const existingStat = safeLstat(targetPath);
  if (existingStat !== null && (existingStat.isSymbolicLink() || !existingStat.isFile())) {
    throw new Error(`Cannot append to '${displayLabel}': target is not a regular file.`);
  }
  fs.appendFileSync(targetPath, content, "utf8");
  const bytesWritten = Buffer.byteLength(content, "utf8");
  return {
    bytesWritten,
    text: `Appended ${bytesWritten} bytes to ${displayLabel}.`,
  };
}

function sha256Hex(text: string): string {
  return crypto.createHash("sha256").update(text, "utf8").digest("hex");
}

function canonicalJsonBytes(value: unknown): Buffer {
  const sortKeys = (item: unknown): unknown => {
    if (Array.isArray(item)) {
      return item.map(sortKeys);
    }
    if (item !== null && typeof item === "object") {
      const sorted: Record<string, unknown> = {};
      for (const key of Object.keys(item as Record<string, unknown>).sort()) {
        sorted[key] = sortKeys((item as Record<string, unknown>)[key]);
      }
      return sorted;
    }
    return item;
  };
  return Buffer.from(JSON.stringify(sortKeys(value)), "utf8");
}

function atomicWriteJson(targetPath: string, value: unknown): void {
  const dir = path.dirname(targetPath);
  fs.mkdirSync(dir, { recursive: true });
  const tempPath = path.join(
    dir,
    `.${path.basename(targetPath)}.${crypto.randomUUID().replace(/-/g, "")}.tmp`,
  );
  try {
    const fd = fs.openSync(tempPath, "wx", 0o600);
    try {
      fs.writeFileSync(fd, canonicalJsonBytes(value));
      fs.fsyncSync(fd);
    } finally {
      fs.closeSync(fd);
    }
    fs.renameSync(tempPath, targetPath);
  } finally {
    try {
      if (fs.existsSync(tempPath)) {
        fs.unlinkSync(tempPath);
      }
    } catch {
      // Best-effort temp cleanup.
    }
  }
}

export function consumeEphemeralMailbox(mailboxRoot: string): string | null {
  const identityPath = path.join(mailboxRoot, "identity.json");
  const pendingPath = path.join(mailboxRoot, "pending.json");
  const claimedPath = path.join(mailboxRoot, "claimed.json");
  const receiptPath = path.join(mailboxRoot, "receipt.json");

  if (!fs.existsSync(identityPath) || !fs.existsSync(pendingPath)) {
    return null;
  }

  let identity: Record<string, unknown>;
  try {
    identity = loadJsonFile<Record<string, unknown>>(identityPath);
  } catch {
    return null;
  }

  try {
    fs.renameSync(pendingPath, claimedPath);
  } catch {
    return null;
  }

  let pending: Record<string, unknown> | null = null;
  try {
    pending = loadJsonFile<Record<string, unknown>>(claimedPath);
    for (const key of ["schema_version", "binding_id", "generation_id"]) {
      if (pending[key] !== identity[key]) {
        throw new Error("ephemeral_identity_mismatch");
      }
    }
    const createdAt = pending.created_at;
    const ttlSeconds = identity.ttl_seconds;
    const nowSeconds = Date.now() / 1000;
    if (
      typeof createdAt !== "number" ||
      typeof ttlSeconds !== "number" ||
      nowSeconds - createdAt > ttlSeconds
    ) {
      throw new Error("ephemeral_pending_stale");
    }
    const payload = pending.ephemeral_current;
    const payloadHash = pending.payload_sha256;
    if (
      typeof payload !== "string" ||
      typeof payloadHash !== "string" ||
      sha256Hex(payload) !== payloadHash
    ) {
      throw new Error("ephemeral_pending_mismatch");
    }
    const receipt = {
      schema_version: "v2",
      binding_id: pending.binding_id,
      generation_id: pending.generation_id,
      request_id: pending.request_id,
      payload_sha256: payloadHash,
      status: "consumed",
      consumed_at: Date.now() / 1000,
    };
    atomicWriteJson(receiptPath, receipt);
    return payload.length > 0 ? payload : null;
  } catch (err: unknown) {
    if (pending !== null) {
      const code = err instanceof Error ? err.message : "ephemeral_mailbox_invalid";
      const safeReceipt = {
        schema_version: pending.schema_version,
        binding_id: pending.binding_id,
        generation_id: pending.generation_id,
        request_id: pending.request_id,
        payload_sha256: pending.payload_sha256,
        status: "error",
        code,
      };
      try {
        atomicWriteJson(receiptPath, safeReceipt);
      } catch {
        // Ignore receipt write errors on failure path.
      }
    }
    return null;
  } finally {
    try {
      if (fs.existsSync(claimedPath)) {
        fs.unlinkSync(claimedPath);
      }
    } catch {
      // Best-effort claimed cleanup.
    }
  }
}

/**
 * Allowed tool names of a background generation, or null for a foreground policy.
 * An unreadable file also yields null: `loadPolicyStrict` then fails the launch.
 */
export function loadBackgroundAllowedTools(
  permissionsPath: string | undefined,
): Set<string> | null {
  if (!permissionsPath || !fs.existsSync(permissionsPath)) {
    return null;
  }
  const parsed = loadJsonFile<{ mode?: unknown; allowed_tools?: unknown }>(permissionsPath);
  if (!parsed || parsed.mode !== "background") {
    return null;
  }
  if (!Array.isArray(parsed.allowed_tools)) {
    throw new Error("Invalid ExoCore Pi background policy");
  }
  return new Set(parsed.allowed_tools.map(String));
}

export function loadPolicyStrict(permissionsPath: string | undefined): RuntimeToolPolicyJson {
  if (!permissionsPath || !fs.existsSync(permissionsPath)) {
    throw new Error("EXOCORE_PI_PERMISSIONS_PATH is missing or unreadable");
  }
  const parsed = loadJsonFile<RuntimeToolPolicyJson>(permissionsPath);
  if (
    !parsed ||
    typeof parsed !== "object" ||
    (parsed.agent_type !== "g045" && parsed.agent_type !== "standard")
  ) {
    throw new Error("Invalid ExoCore Pi permissions policy");
  }
  return parsed;
}
