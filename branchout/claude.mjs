// Runs in a store share client history. Every branch gets a fresh session and cwd.
import {
  query,
  forkSession,
  getSessionMessages,
} from "@anthropic-ai/claude-agent-sdk";
import { readFileSync } from "node:fs";
const job = JSON.parse(readFileSync(0, "utf8"));
const emit = (event, rest = {}) =>
  console.log(JSON.stringify({ event, ...rest }));
const env = {
  ...process.env,
  ANTHROPIC_BASE_URL: job.url,
  ANTHROPIC_API_KEY: "local-relay",
  CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: "1",
  DISABLE_AUTOUPDATER: "1",
  DISABLE_TELEMETRY: "1",
  DISABLE_ERROR_REPORTING: "1",
  ENABLE_TOOL_SEARCH: "false",
};
const methods = ["read_file", "list_files", "replace_text", "write_file"];
if (job.check) methods.push("run_check");
let session;
if (job.recovery) {
  const { sessionId, lastCall, atEnd } = job.recovery;
  if (sessionId && (lastCall || atEnd)) {
    const msgs = await getSessionMessages(sessionId);
    const cut = atEnd
      ? msgs.at(-1)
      : msgs.findLast(
          (m) =>
            Array.isArray(m.message?.content) &&
            m.message.content.some(
              (b) => b.type === "tool_result" && b.tool_use_id === lastCall,
            ),
        );
    if (cut) {
      session = (await forkSession(sessionId, { upToMessageId: cut.uuid }))
        .sessionId;
      emit("fork", {
        sessionId: session,
        sourceSession: sessionId,
        through: cut.uuid,
      });
    } else if (atEnd) throw Error("No native Claude history at end point");
  }
  if (!session && atEnd)
    throw Error("Native session required for a completed-session follow-up");
  if (!session)
    emit("prefix_only", { reason: "no native tool-result UUID for this cut" });
}
for (const [index, prompt] of job.prompts.entries()) {
  const options = {
    cwd: job.work,
    env,
    model: job.model,
    tools: [],
    settingSources: [],
    allowedTools: methods.map((x) => "mcp__repo__" + x),
    mcpServers: {
      repo: {
        command: job.python,
        args: [job.fileserver, job.work, JSON.stringify(job.check), ...job.guestArgs],
      },
    },
    strictMcpConfig: true,
    maxTurns: job.maxSteps,
    persistSession: true,
    systemPrompt: {
      type: "preset",
      preset: "claude_code",
      append: job.instructions,
    },
    ...(session ? { resume: session } : {}),
    stderr: (s) => {
      if (/error/i.test(s)) process.stderr.write(s.slice(0, 500) + "\n");
    },
  };
  let end = false;
  let finalText = "";
  for await (const msg of query({ prompt, options })) {
    if (msg.type === "system" && msg.subtype === "init") {
      session = msg.session_id;
      emit("begin", { sessionId: session, index });
    }
    if (msg.type === "result") {
      if (msg.subtype !== "success" || msg.is_error)
        throw Error(
          "Claude completion failed: " +
            (msg.result || JSON.stringify(msg.errors) || msg.subtype),
        );
      finalText = msg.result;
      end = true;
    }
  }
  if (!end) throw Error("No result from Claude SDK");
  emit("complete", { sessionId: session, index, text: finalText });
}
