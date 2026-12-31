/**
 * ExoCore Runtime generation-private Pi extension (Issue #153).
 *
 * Delegates pure path/operation/mailbox logic to `./exocore_policy_gate.ts`.
 */

import fs from "node:fs";
import path from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { createMcpExtension } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import {
  buildStandardScopeSection,
  consumeEphemeralMailbox,
  evaluateStandardToolCall,
  executeControlledAppend,
  isWithinRealRoot,
  loadActiveTurnReadRoots,
  loadBackgroundAllowedTools,
  loadJsonFile,
  loadPolicyStrict,
  resolveStandardPath,
} from "./exocore_policy_gate.ts";

export * from "./exocore_policy_gate.ts";

export default function exocoreExtension(pi: ExtensionAPI): void {
  const permissionsPath = process.env.EXOCORE_PI_PERMISSIONS_PATH;
  const activeTurnRootsPath = process.env.EXOCORE_PI_ACTIVE_TURN_ROOTS_PATH;
  const mcpConfigPath = process.env.EXOCORE_PI_MCP_CONFIG_PATH;
  const mcpLogPath = process.env.EXOCORE_PI_MCP_LOG_PATH;
  const mcpStartupWaitMs = Number(process.env.EXOCORE_PI_MCP_STARTUP_WAIT_MS || "15000");
  const mailboxRoot = process.env.EXOCORE_PI_MAILBOX_ROOT;

  const backgroundTools = loadBackgroundAllowedTools(permissionsPath);
  const policy = backgroundTools === null ? loadPolicyStrict(permissionsPath) : null;

  if (mcpConfigPath && fs.existsSync(mcpConfigPath)) {
    const mcpFactory = createMcpExtension({
      loadConfig: () => loadJsonFile(mcpConfigPath),
      logPath: mcpLogPath,
      startupWaitMs:
        Number.isFinite(mcpStartupWaitMs) && mcpStartupWaitMs > 0
          ? mcpStartupWaitMs
          : 15000,
    });
    mcpFactory(pi);
  }

  // Disable native auto-compaction without writing `~/.pi/agent/settings.json`.
  pi.on("session_before_compact", async () => {
    return { cancel: true };
  });

  // Per-turn ephemeral hot-injection from ExoCore mailbox (`context_with_system`).
  let activeTurnEphemeral: string | null = null;
  let mailboxConsumedForTurn = false;

  pi.on("context_with_system", async (event) => {
    if (!mailboxConsumedForTurn && mailboxRoot) {
      activeTurnEphemeral = consumeEphemeralMailbox(mailboxRoot);
      mailboxConsumedForTurn = true;
    }
    if (!activeTurnEphemeral) {
      return { messages: event.messages };
    }
    const ephemeralMessage = {
      role: "user" as const,
      content: [{ type: "text" as const, text: activeTurnEphemeral }],
      timestamp: Date.now(),
    };
    return {
      messages: [...event.messages, ephemeralMessage],
    };
  });

  // Track verified `append` resolutions from `tool_call` -> `execute`.
  const verifiedAppendCalls = new Map<
    string,
    { resolvedPath: string; logicalPath: string; realRoot: string }
  >();

  pi.on("agent_settled", async () => {
    activeTurnEphemeral = null;
    mailboxConsumedForTurn = false;
    verifiedAppendCalls.clear();
  });

  if (backgroundTools !== null) {
    pi.on("tool_call", async (event) =>
      backgroundTools.has(event.toolName)
        ? undefined
        : { block: true, reason: "Tool is not part of this background activity." },
    );
  }
  if (policy === null) {
    return;
  }

  if (policy.agent_type === "standard") {
    const scopeSection = buildStandardScopeSection(policy);
    pi.on("before_agent_start", async (event) => {
      if (event.systemPromptOptions && event.systemPromptOptions.sections) {
        (event.systemPromptOptions.sections as Record<string, string>)["file_scopes"] =
          scopeSection;
      }
      return undefined;
    });

    pi.on("tool_call", async (event) => {
      const activeRoots = loadActiveTurnReadRoots(activeTurnRootsPath);
      const outcome = evaluateStandardToolCall(
        event.toolName,
        event.input as Record<string, unknown> | undefined,
        policy,
        activeRoots,
      );
      if (outcome.block) {
        return {
          block: true,
          reason: outcome.reason ?? "Tool call blocked by ExoCore tier policy.",
        };
      }
      if (outcome.rewrittenPath && event.input && typeof event.input === "object") {
        (event.input as Record<string, unknown>).path = outcome.rewrittenPath;
        if (event.toolName === "append" && outcome.logicalPath && outcome.realRoot) {
          verifiedAppendCalls.set(event.toolCallId, {
            resolvedPath: outcome.rewrittenPath,
            logicalPath: outcome.logicalPath,
            realRoot: outcome.realRoot,
          });
        }
      }
      return undefined;
    });
  }

  if (policy.allow_append) {
    pi.registerTool({
      name: "append",
      label: "Append File",
      description:
        policy.agent_type === "standard"
          ? "Append UTF-8 text to a file under 'agora/<relative_path>'. Parent directory must already exist; never overwrites existing content."
          : "Append UTF-8 text to a file whose parent directory already exists; never overwrites existing content.",
      promptSnippet:
        policy.agent_type === "standard"
          ? "append(path, content): append UTF-8 text under agora/<relative_path> (parent directory must exist; no overwrite)."
          : "append(path, content): append UTF-8 text to a file whose parent directory already exists.",
      parameters: Type.Object({
        path: Type.String({
          description:
            policy.agent_type === "standard"
              ? "Logical file path under agora/ (e.g. 'agora/notes.md')."
              : "File path to append to.",
        }),
        content: Type.String({
          description: "UTF-8 text content to append.",
        }),
      }),
      async execute(toolCallId, params, _signal, _onUpdate, ctx) {
        let targetPath: string;
        let displayLabel: string;

        if (policy.agent_type === "standard") {
          const verified = verifiedAppendCalls.get(toolCallId);
          verifiedAppendCalls.delete(toolCallId);
          if (verified) {
            targetPath = verified.resolvedPath;
            displayLabel = verified.logicalPath;
            if (!isWithinRealRoot(targetPath, verified.realRoot)) {
              throw new Error(`Cannot append to '${displayLabel}': path escapes boundary.`);
            }
          } else {
            const decision = resolveStandardPath(
              params.path,
              "append",
              policy,
              loadActiveTurnReadRoots(activeTurnRootsPath),
            );
            if (!decision.ok || !decision.resolvedPath || !decision.logicalPath) {
              throw new Error(decision.reason ?? "Append path denied.");
            }
            targetPath = decision.resolvedPath;
            displayLabel = decision.logicalPath;
          }
        } else {
          targetPath = path.isAbsolute(params.path)
            ? params.path
            : path.resolve(ctx.cwd, params.path);
          displayLabel = params.path;
        }

        const result = executeControlledAppend(targetPath, displayLabel, params.content);
        return {
          content: [{ type: "text", text: result.text }],
          details: { path: displayLabel, bytesWritten: result.bytesWritten },
        };
      },
    });
  }
}
