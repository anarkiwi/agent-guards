// Tests for the guards plugin: each opencode tool call maps to the guard
// payload the Python guards expect, the tool map follows policy.json, and a
// denial or a broken guard rejects.
import assert from "node:assert/strict"
import { execFileSync } from "node:child_process"
import fs from "node:fs"
import os from "node:os"
import path from "node:path"
import { before, test } from "node:test"
import { fileURLToPath } from "node:url"

const HERE = path.dirname(fileURLToPath(import.meta.url))
const ROOT = path.resolve(HERE, "..", "..")
const GUARDS = path.join(ROOT, "guards")
const POLICY = path.join(ROOT, "policy.json")
const BAD_PY = "def f( a ):\n  return  a\n"
const GOOD_PY = "def f(a):\n    return a\n"

let repo

function git(...args) {
  execFileSync("git", ["-C", repo, ...args], { stdio: "pipe" })
}

function stage(name, content) {
  fs.writeFileSync(path.join(repo, name), content)
  git("add", name)
}

async function hook(directory = repo, module = "./guards.js") {
  const { Guards } = await import(module)
  return (await Guards({ directory }))["tool.execute.before"]
}

function call(tool, args) {
  return [{ tool, sessionID: "s", callID: "c" }, { args }]
}

function scratchDir(prefix) {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix))
}

function withEnv(vars, body) {
  const saved = Object.fromEntries(Object.keys(vars).map((k) => [k, process.env[k]]))
  Object.assign(process.env, vars)
  const restore = () => {
    for (const [k, v] of Object.entries(saved)) {
      if (v === undefined) delete process.env[k]
      else process.env[k] = v
    }
  }
  return body().finally(restore)
}

before(() => {
  process.env.AGENT_GUARDS_DIR = GUARDS
  process.env.AGENT_GUARDS_POLICY = POLICY
  process.env.AGENT_GUARDS_PYTHON ??= "python3"
  process.env.GIT_CONFIG_GLOBAL = os.devNull
  process.env.GIT_CONFIG_SYSTEM = os.devNull
  repo = scratchDir("guards-")
  git("init", "--quiet", "--initial-branch=main")
  git("config", "user.email", "hook@example.invalid")
  git("config", "user.name", "Hook Test")
  git("commit", "--quiet", "--allow-empty", "-m", "root")
})

test("unformatted commit is denied with the formatter's fix", async () => {
  stage("bad.py", BAD_PY)
  await assert.rejects((await hook())(...call("bash", { command: "git commit -m wip" })), {
    message: /black bad\.py/,
  })
})

test("formatted commit passes", async () => {
  stage("bad.py", GOOD_PY)
  await (await hook())(...call("bash", { command: "git commit -m wip" }))
})

test("workdir is resolved against the session directory", async () => {
  fs.mkdirSync(path.join(repo, "sub"), { recursive: true })
  stage("sub/bad.py", BAD_PY)
  const run = await hook()
  await assert.rejects(run(...call("bash", { command: "git commit -m wip", workdir: "sub" })), {
    message: /bad\.py/,
  })
})

test("worktree outside the session repo is denied", async () => {
  await assert.rejects((await hook())(...call("bash", { command: "git worktree add ../x" })), {
    message: /worktrees must live inside/,
  })
})

test("the install guard redirects to the approved disassembler", async () => {
  await assert.rejects((await hook())(...call("bash", { command: "pip install py65" })), {
    message: /dejennings dis/,
  })
})

test("every shell guard in the policy runs, including wait_guard", async () => {
  await assert.rejects((await hook())(...call("bash", { command: "gh pr checks 7 --watch" })), {
    message: /agent-wait pr <PR> --merge/,
  })
})

test("wait_guard denies from the waiter registry of the plugin's policy", async () => {
  const dir = scratchDir("registry-")
  const policy = JSON.parse(fs.readFileSync(POLICY, "utf8"))
  policy.waiters.find((w) => w.name === "run").usage = "agent-wait run <id> --custom"
  const file = path.join(dir, "policy.json")
  fs.writeFileSync(file, JSON.stringify(policy))
  await withEnv({ AGENT_GUARDS_POLICY: file }, async () => {
    const run = await hook()
    await assert.rejects(run(...call("bash", { command: "gh run watch 5" })), {
      message: /agent-wait run <id> --custom/,
    })
    await run(...call("bash", { command: "agent-wait run 5" }))
  })
})

test("every denying guard is reported", async () => {
  stage("note.py", "# added 2024-05-01\ndef f( a ):\n  return  a\n")
  const command = "git commit -m wip && git worktree add ../x"
  await assert.rejects((await hook())(...call("bash", { command })), ({ message }) => {
    assert.match(message, /black/)
    assert.match(message, /a date/)
    assert.match(message, /worktrees must live inside/)
    return true
  })
})

test("python write with consecutive comments is denied", async () => {
  const args = { filePath: "m.py", content: "# a\n# b\nx = 1\n" }
  await assert.rejects((await hook())(...call("write", args)), { message: /consecutive/ })
})

test("python edit with consecutive comments is denied", async () => {
  const args = { filePath: "m.py", oldString: "x", newString: "# a\n# b\nx = 1\n" }
  await assert.rejects((await hook())(...call("edit", args)), { message: /consecutive/ })
})

test("python edit with a terse replacement passes", async () => {
  const args = { filePath: "m.py", oldString: "x", newString: "y = 1  # radius\n" }
  await (await hook())(...call("edit", args))
})

test("tools without a guard pass untouched", async () => {
  await (await hook())(...call("read", { filePath: "/etc/passwd" }))
})

test("missing args pass as empty input", async () => {
  await (await hook())(...call("bash", undefined))
})

test("a guard that cannot run rejects rather than allowing", async () => {
  await withEnv({ AGENT_GUARDS_DIR: path.join(GUARDS, "missing") }, async () => {
    await assert.rejects((await hook())(...call("bash", { command: "ls" })), {
      message: /guard failed to run/,
    })
  })
})

test("the legacy OPENAGENT_GUARDS name still selects the guard directory", async () => {
  delete process.env.AGENT_GUARDS_DIR
  try {
    await withEnv({ OPENAGENT_GUARDS: path.join(GUARDS, "missing") }, async () => {
      await assert.rejects((await hook())(...call("bash", { command: "ls" })), {
        message: /guard failed to run/,
      })
    })
  } finally {
    process.env.AGENT_GUARDS_DIR = GUARDS
  }
})

test("session outside any repo is unconstrained", async () => {
  const dir = scratchDir("norepo-")
  await (await hook(dir))(...call("bash", { command: "git worktree add /elsewhere" }))
})

test("the policy beside the plugin decides which tools are guarded", async () => {
  const dir = scratchDir("plugin-")
  fs.copyFileSync(path.join(HERE, "guards.js"), path.join(dir, "guards.js"))
  const policy = JSON.parse(fs.readFileSync(POLICY, "utf8"))
  policy.clients.opencode.write = ["write"]
  fs.writeFileSync(path.join(dir, "policy.json"), JSON.stringify(policy))
  const args = { filePath: "m.py", content: "# a\n# b\nx = 1\n", newString: "# a\n# b\n" }
  await withEnv({ AGENT_GUARDS_POLICY: "" }, async () => {
    delete process.env.AGENT_GUARDS_POLICY
    const run = await hook(repo, path.join(dir, "guards.js"))
    await assert.rejects(run(...call("write", args)), { message: /consecutive/ })
    await run(...call("edit", args))
  })
})

test("startup runs the SessionStart guards whose matcher accepts startup", async () => {
  const guards = scratchDir("startup-")
  const record = (name) =>
    "import os, sys\n" +
    `open(os.path.join(os.environ["CLAUDE_PROJECT_DIR"], "${name}.json"), "w")` +
    ".write(sys.stdin.read())\n"
  fs.writeFileSync(path.join(guards, "boot.py"), record("boot"))
  fs.writeFileSync(path.join(guards, "resume.py"), record("resume"))
  fs.writeFileSync(path.join(guards, "any.py"), record("any"))
  const policy = {
    clients: { opencode: { shell: [], write: [] } },
    events: {
      SessionStart: [
        { matcher: "startup|clear", timeout: 30, guards: ["boot"] },
        { matcher: "resume", guards: ["resume"] },
        { guards: ["any"] },
      ],
    },
  }
  const file = path.join(guards, "policy.json")
  fs.writeFileSync(file, JSON.stringify(policy))
  const dir = scratchDir("session-")
  await withEnv({ AGENT_GUARDS_DIR: guards, AGENT_GUARDS_POLICY: file }, () => hook(dir))
  const event = JSON.parse(fs.readFileSync(path.join(dir, "boot.json"), "utf8"))
  assert.deepEqual(event, { hook_event_name: "SessionStart", source: "startup", cwd: dir })
  assert.ok(fs.existsSync(path.join(dir, "any.json")))
  assert.ok(!fs.existsSync(path.join(dir, "resume.json")))
})
