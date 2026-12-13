import type { Plugin, PluginModule } from "@opencode-ai/plugin"
import type { Plugin as ServerPlugin } from "@opencode/plugin"
import { execFile } from "node:child_process"
import { promisify } from "node:util"

// RTK owns the rewrite rules. OpenCode evaluates the resulting command.
// Requires rtk >= 0.25.0 in PATH.
const runRtk = promisify(execFile)
const options = { timeout: 5_000, windowsHide: true }

async function createRewriter() {
  try {
    await runRtk("rtk", ["--version"], options)
  } catch (error) {
    console.warn("[rtk] Cannot start RTK:", error instanceof Error ? error.message : String(error))
    return
  }

  let warned = false
  return async (command: string): Promise<string> => {
    if (!command) return command
    try {
      const { stdout } = await runRtk("rtk", ["rewrite", "--", command], options)
      return stdout.trim() || command
    } catch (error) {
      if (error instanceof Error && "code" in error) {
        if (error.code === 1 || error.code === 2) return command
        // Exit 3 carries a rewrite for the host to evaluate under its own permissions.
        if (error.code === 3 && "stdout" in error && typeof error.stdout === "string") {
          return error.stdout.trim() || command
        }
      }
      if (!warned) console.warn("[rtk] Could not rewrite the command:", error instanceof Error ? error.name : String(error))
      warned = true
      return command
    }
  }
}

export const RtkOpenCodePlugin: Plugin = async () => {
  const rewrite = await createRewriter()
  if (!rewrite) return {}
  return {
    "tool.execute.before": async (input, output) => {
      const tool = input.tool.toLowerCase()
      if (tool !== "bash" && tool !== "shell") return
      const args: unknown = output.args
      if (!args || typeof args !== "object" || !("command" in args) || typeof args.command !== "string") return
      args.command = await rewrite(args.command)
    },
  }
}

const v2Rtk: Parameters<typeof ServerPlugin.define>[0] = {
  id: "rtk",
  async setup(ctx) {
    const rewrite = await createRewriter()
    if (!rewrite) return
    await ctx.tool.hook("execute.before", async (event) => {
      if (event.tool !== "bash" && event.tool !== "shell") return
      const input = event.input
      if (!input || typeof input !== "object" || !("command" in input) || typeof input.command !== "string") return
      const command = await rewrite(input.command)
      if (command !== input.command) event.input = { ...input, command }
    })
  },
}

export default { ...v2Rtk, server: RtkOpenCodePlugin } satisfies PluginModule
