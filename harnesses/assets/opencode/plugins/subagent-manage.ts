import { Plugin } from "@opencode/plugin"

type ManageAction = "list" | "send" | "interrupt" | "delete"

function field(input: unknown, key: string): unknown {
  if (typeof input !== "object" || input === null) return undefined
  return (input as Record<string, unknown>)[key]
}

function parseAction(input: unknown): ManageAction {
  const value = field(input, "action")
  if (value === "list" || value === "send" || value === "interrupt" || value === "delete") return value
  throw new Error("action must be one of: list, send, interrupt, delete")
}

function requireText(input: unknown, key: string): string {
  const value = field(input, key)
  if (typeof value !== "string" || value.trim().length === 0) throw new Error(`${key} is required`)
  return value
}

function optionalText(input: unknown, key: string): string | undefined {
  const value = field(input, key)
  if (value === undefined) return undefined
  if (typeof value !== "string" || value.trim().length === 0) {
    throw new Error(`${key} must be a non-empty string when provided`)
  }
  return value
}

export default Plugin.define({
  id: "gtd-subagent-manage",
  async setup(ctx) {
    await ctx.tool.transform((editor) => {
      editor.add({
        name: "subagent_manage",
        description:
          "Manage child subagent sessions. `list` returns children of the calling session (or `parentID`); `send` delivers a follow-up prompt to an idle or running child; `interrupt` stops its current run; `delete` removes it and its children.",
        options: { codemode: true },
        input: {
          type: "object",
          properties: {
            action: { type: "string", enum: ["list", "send", "interrupt", "delete"] },
            sessionID: { type: "string", description: "Target child session ID for send, interrupt, or delete." },
            parentID: { type: "string", description: "Parent session ID for list; defaults to the calling session." },
            prompt: { type: "string", description: "Follow-up message for send." },
          },
          required: ["action"],
          additionalProperties: false,
        },
        execute: async (input, context) => {
          const action = parseAction(input)

          if (action === "list") {
            const parentID = optionalText(input, "parentID") ?? context.sessionID
            const page = await ctx.session.list({ parentID, limit: 100 })
            const rows = page.data.map((session) => ({
              sessionID: session.id,
              title: session.title,
              agent: session.agent,
              parentID: session.parentID,
              outcome: session.outcome,
              updated: session.time.updated,
            }))
            return { content: JSON.stringify(rows) }
          }

          const sessionID = requireText(input, "sessionID")
          const session = await ctx.session.get({ sessionID })
          await ctx.permission.assert({
            sessionID: context.sessionID,
            agent: context.agent,
            source: { type: "tool", messageID: context.messageID, id: context.id },
            action: "subagent",
            resources: [session.agent],
          })

          if (action === "send") {
            await ctx.session.prompt({ sessionID, text: requireText(input, "prompt") })
            return { content: `Sent follow-up to ${sessionID}.` }
          }
          if (action === "interrupt") {
            const result = await ctx.session.interrupt({ sessionID, resume: false })
            return { content: result.interrupted ? `Interrupted ${sessionID}.` : `${sessionID} was not running.` }
          }
          await ctx.session.remove({ sessionID })
          return { content: `Deleted ${sessionID} and its child sessions.` }
        },
      })
    })

    const tools = await ctx.tool.list()
    console.log(
      `gtd-subagent-manage: subagent_manage registered=${tools.some((tool) => tool.id === "subagent_manage")}`,
    )
  },
})
