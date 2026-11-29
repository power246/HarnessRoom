import assert from 'node:assert/strict'
import test from 'node:test'
import { onlyWorkRequest } from '../integrations/dsh/web-chat.js'

test('identify a DSH request before and after clock and project context are inserted', () => {
  const input = (kind, rpcId) => ({ type: 'user/message', data: { source: { kind, rpcId } } })
  const events = [input('user', 'room-question'), input('time-context'), input('agent-instructions')]
  assert.equal(onlyWorkRequest([], ['room-question']), 'room-question')
  assert.equal(onlyWorkRequest(events, ['room-question']), 'room-question')
  assert.equal(onlyWorkRequest(events), 'room-question')
  assert.equal(onlyWorkRequest([...events, input('user')], ['room-question']), null)
  assert.equal(onlyWorkRequest(events, ['second-question']), null)
})
