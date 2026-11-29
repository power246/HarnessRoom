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

export function enableWebChat(ctx) {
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
      const spaces = await ctx.workspaceRegistry.list()
      if (
        !spaces.some(
          (w) => path.resolve(w.path) === path.resolve(project) && w.sessionIds.includes(sessionId),
        ) ||
        ctx.workspaceRegistry.archivedSessionIds.includes(sessionId)
      )
        return json(400, { error: '会话不在该项目中。' })
      if (req.url === '/prompt') {
        const result = await ctx.sessionController.prompt(
          { sessionId, requestId, mode: 'queue', content: [{ type: 'text', text }] },
          AbortSignal.timeout(10000),
        )
        if (!result.accepted) return json(409, { error: 'DSH 尚未接受消息。' })
        return json(200, { accepted: true })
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
