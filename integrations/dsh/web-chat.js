import { createServer } from 'node:http'
import { randomBytes } from 'node:crypto'
import { homedir } from 'node:os'
import { writeFile, readFile, unlink } from 'node:fs/promises'
import path from 'node:path'

function finalReply(events, requestId) {
  let matching = false
  let answer = ''
  for (const event of events) {
    const { type, data } = event
    if (type === 'turn/start') {
      matching = false
      answer = ''
    } else if (type === 'user/message' && data.source?.kind === 'user') {
      if (matching && data.source?.rpcId !== requestId)
        throw new Error('本轮还收到了其他输入，请在 DSH 核对。')
      matching = data.source?.rpcId === requestId
    } else if (matching && type === 'assistant/message') {
      answer = data.message.content
        .filter((p) => p.type === 'text')
        .map((p) => p.text)
        .join('')
    } else if (matching && type === 'turn/end') {
      if (data.reason?.kind !== 'completed' || !answer) throw new Error('DSH 本轮没有最终答复。')
      return answer
    }
  }
  return null
}

// DSH writes clock and project instructions as user/message events too.
function workInput(source) {
  return !['time-context', 'agent-instructions'].includes(source?.kind)
}

export function onlyWorkRequest(events, claimedSources = []) {
  const sources = new Set(claimedSources)
  for (const event of events)
    if (event.type === 'user/message' && workInput(event.data.source))
      sources.add(event.data.source?.rpcId || null)
  const [onlySource] = sources
  return sources.size === 1 ? onlySource : null
}

export function enableWebChat(ctx) {
  const claims = new Map()
  ctx.on('agent/inbox/claimed', ({ agent, message, turn }) => {
    if (!workInput(message.source)) return
    const id = agent.session.id
    const entry = claims.get(id)
    const sources = entry?.turn === turn ? entry.sources : []
    sources.push(message.source?.rpcId || null)
    claims.set(id, {turn, sources})
  })
  ctx.on('session/event', (session, event) => {
    if (event.type === 'turn/end' && claims.get(session.id)?.turn === event.data.turn)
      claims.delete(session.id)
  })
  const token = randomBytes(32).toString('hex')
  const file = path.join(process.env.DSH_HOME || path.join(homedir(), '.dsh'), 'harnessroom-web.json')
  const server = createServer(async (req, res) => {
    function json(status, data) {
      res.writeHead(status, { 'content-type': 'application/json;charset=utf-8' })
      res.end(JSON.stringify(data))
    }
    if (req.method !== 'POST' || req.headers.authorization !== 'Bearer ' + token) return json(403, {})
    try {
      const chunks = []
      for await (const chunk of req) chunks.push(chunk)
      const { sessionId, requestId, text, project } = JSON.parse(Buffer.concat(chunks))
      if (req.url === '/project') {
        if (typeof project !== 'string' || !path.isAbsolute(project))
          return json(400, { error: '请选择完整的工作区路径。' })
        const existing = await ctx.workspaceRegistry.resolveByPath(project)
        if (!existing) await ctx.workspaceRegistry.create(project)
        return json(200, { registered: true })
      }
      const spaces = await ctx.workspaceRegistry.list()
      if (
        !spaces.some(
          (w) => path.resolve(w.path) === path.resolve(project) && w.sessionIds.includes(sessionId),
        ) ||
        ctx.workspaceRegistry.archivedSessionIds.includes(sessionId)
      )
        return json(400, { error: '会话不在该项目中。' })
      if (req.url === '/prompt') {
        const recorded = ctx.sessions.get(sessionId)?.snapshotEvents() || []
        if (recorded.some(e => e.type === 'user/message' && e.data.source?.rpcId === requestId))
          return json(200, { accepted: true })
        // DSH preserves its inbox on cancel but waits for a new wake. Keep our
        // next request in the bridge until DSH can start it as its own turn.
        const boundary = recorded.findLast(e => e.type === 'turn/start' || e.type === 'turn/end')
        if (boundary?.type === 'turn/start') return json(409, { error: 'DSH 正在回答上一条消息。' })
        const result = await ctx.sessionController.prompt(
          { sessionId, requestId, mode: 'queue', content: [{ type: 'text', text }] },
          AbortSignal.timeout(10000),
        )
        if (!result.accepted) return json(409, { error: 'DSH 尚未接受消息。' })
        return json(200, { accepted: true })
      }
      if (req.url === '/stop') {
        const session = ctx.sessions.get(sessionId)
        const events = session?.snapshotEvents() || []
        const start = events.findLastIndex(e => e.type === 'turn/start')
        if (start < 0 || events.slice(start).some(e => e.type === 'turn/end'))
          return json(200, { status: 'idle' })
        const turn = events[start].data.turn
        const claimed = claims.get(sessionId)
        const receipt = onlyWorkRequest(events.slice(start), claimed?.turn === turn ? claimed.sources : [])
        if (requestId && receipt !== requestId) return json(200, { status: 'unmatched' })
        // No await between inspecting the turn and cancelling on the host event loop.
        ctx.sessionController.cancel({ sessionId })
        for (let attempt = 0; attempt < 80; attempt++) {
          const end = session.snapshotEvents().findLast(e => e.type === 'turn/end' && e.data.turn === turn)
          if (end) {
            const reason = end.data.reason
            const stopped = reason?.kind === 'aborted' && reason.reason?.kind === 'user'
            return json(200, { status: stopped ? 'stopped' : reason?.kind === 'completed' ? 'finished' : 'unknown',
              stopped_receipts: stopped && receipt ? [receipt] : [] })
          }
          await new Promise(resolve => setTimeout(resolve, 100))
        }
        return json(200, { status: 'unknown' })
      }
      if (req.url === '/reply') {
        const session = ctx.sessions.get(sessionId)
        if (session) return json(200, { answer: finalReply(session.snapshotEvents(), requestId) })
        const handle = await ctx.sessionPersistence.open(sessionId, 'read')
        try {
          const snapshot = await handle.read()
          return json(200, { answer: finalReply(snapshot.events, requestId) })
        } finally {
          await handle.close()
        }
      }
      json(404, {})
    } catch (e) {
      json(e.name === 'TimeoutError' || e.name === 'AbortError' ? 504 : 400, { error: e.message })
    }
  })
  let published
  server.listen(0, '127.0.0.1', () => {
    published = writeFile(
      file,
      JSON.stringify({ url: 'http://127.0.0.1:' + server.address().port, token }),
      { mode: 0o600 },
    )
    published.catch((e) => ctx.logger.warn(e.message))
  })
  ctx.on('dispose', async () => {
    server.close()
    await published
    try {
      if (JSON.parse(await readFile(file, 'utf8')).token === token) await unlink(file)
    } catch (e) {
      if (e.code !== 'ENOENT') throw e
    }
  })
}
