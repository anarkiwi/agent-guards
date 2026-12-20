// opencode plugin running the agent-guards hooks as Claude Code runs them from
// its settings: at startup the SessionStart guards, and before each tool call
// the PreToolUse guards policy.json assigns to that tool's class. Each guard
// reads the Claude Code hook payload on stdin and prints a deny decision or
// nothing. A denial, or a PreToolUse guard that fails to run, aborts the call.
// Guards read the same policy file, so wait_guard denies from its waiter registry.
import { execFile } from "node:child_process"
import fs from "node:fs"
import path from "node:path"
import { fileURLToPath } from "node:url"

const HERE = path.dirname(fileURLToPath(import.meta.url))

function setting(name, legacy, fallback) {
  return process.env[name] ?? process.env[legacy] ?? fallback
}

function load(file) {
  const policy = JSON.parse(fs.readFileSync(file, "utf8"))
  const tools = {}
  for (const group of policy.events.PreToolUse ?? []) {
    for (const tool of policy.clients.opencode[group.class]) {
      tools[tool] ??= { kind: group.class, guards: [] }
      tools[tool].guards.push(...group.guards)
    }
  }
  const startup = (policy.events.SessionStart ?? []).filter(
    (group) => !group.matcher || new RegExp(`^(?:${group.matcher})$`).test("startup"),
  )
  return { tools, startup }
}

function payload(tool, kind, args, directory) {
  const base = { hook_event_name: "PreToolUse" }
  if (kind === "shell") {
    return {
      ...base,
      tool_name: "Bash",
      cwd: args.workdir ? path.resolve(directory, args.workdir) : directory,
      tool_input: { command: args.command ?? "" },
    }
  }
  if (tool === "write") {
    return {
      ...base,
      tool_name: "Write",
      tool_input: { file_path: args.filePath ?? "", content: args.content ?? "" },
    }
  }
  return {
    ...base,
    tool_name: "Edit",
    tool_input: { file_path: args.filePath ?? "", new_string: args.newString ?? "" },
  }
}

function run(python, script, event, options) {
  return new Promise((resolve) => {
    const child = execFile(python, [script], options, (error, stdout, stderr) => {
      resolve({ error, stdout, stderr })
    })
    child.stdin.on("error", () => {})
    child.stdin.end(event)
  })
}

function verdict(name, { error, stdout, stderr }) {
  if (error) {
    return `${name} guard failed to run: ${stderr.trim() || error.message}`
  }
  const out = stdout.trim()
  if (!out) return null
  const hook = JSON.parse(out).hookSpecificOutput
  return hook?.permissionDecision === "deny" ? hook.permissionDecisionReason : null
}

export const Guards = async ({ directory }) => {
  const dir = setting("AGENT_GUARDS_DIR", "OPENAGENT_GUARDS", "/usr/local/lib/agent-guards")
  const python = setting("AGENT_GUARDS_PYTHON", "OPENAGENT_GUARD_PYTHON", "/usr/bin/python3")
  const policy = process.env.AGENT_GUARDS_POLICY || path.join(HERE, "policy.json")
  const { tools, startup } = load(policy)
  const options = {
    cwd: directory,
    env: { ...process.env, CLAUDE_PROJECT_DIR: directory, AGENT_GUARDS_POLICY: policy },
    maxBuffer: 16 * 1024 * 1024,
  }
  const script = (name) => path.join(dir, `${name}.py`)

  const session = JSON.stringify({ hook_event_name: "SessionStart", source: "startup", cwd: directory })
  await Promise.all(
    startup.flatMap((group) =>
      group.guards.map((name) =>
        run(python, script(name), session, { ...options, timeout: (group.timeout ?? 60) * 1000 }),
      ),
    ),
  )

  return {
    "tool.execute.before": async (input, output) => {
      const entry = tools[input.tool]
      if (!entry) return
      const event = JSON.stringify(payload(input.tool, entry.kind, output.args ?? {}, directory))
      const results = await Promise.all(
        entry.guards.map((name) => run(python, script(name), event, options)),
      )
      const reasons = entry.guards.map((name, i) => verdict(name, results[i])).filter(Boolean)
      if (reasons.length) throw new Error(reasons.join("\n\n"))
    },
  }
}
