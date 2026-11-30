'use strict'
const $ = (id) => document.getElementById(id)
const names = { codex: 'Codex', dsh: 'DSH', astrbot: 'AstrBot', antigravity: 'Antigravity' }
const user = 'local:user'
let token = sessionStorage.getItem('harnessroom.token') || ''
let workspace = sessionStorage.getItem('harnessroom.workspace') || '', workspaces = [], switching = 0
let rooms = [],
  hosts = [],
  room = null,
  view = 'chat',
  snapshot = {},
  items = [],
  states = [],
  mentions = new Set(),
  quote = null
let drafts = new Map(),
  older = false,
  pendingRequest = null,
  refreshing = false,
  epoch = 0,
  dialogVersion = 0
function el(tag, content, cls) {
  const node = document.createElement(tag)
  if (content !== undefined) node.textContent = content
  if (cls) node.className = cls
  return node
}
function button(label, fn, cls) {
  const node = el('button', label, cls)
  node.type = 'button'
  node.onclick = () => run(fn)
  return node
}
function run(fn) {
  return Promise.resolve()
    .then(fn)
    .catch((error) => report(error.message))
}
function report(message = '') {
  if ($('dialog').open && message) {
    let error = $('dialog-body').querySelector('.error')
    if (!error) {
      error = el('p', '', 'error')
      error.setAttribute('role', 'alert')
      $('dialog-body').prepend(error)
    }
    error.textContent = message
    return
  }
  $('notice').textContent = message
  $('notice').hidden = !message
}
async function api(name, args = {}) {
  const r = await fetch('/ui/' + name, {
    method: 'POST',
    headers: { Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' },
    body: JSON.stringify({ workspace, ...args }),
  })
  if (r.status === 401) {
    sessionStorage.removeItem('harnessroom.token')
    $('dialog').close()
    $('app').hidden = true
    $('login').hidden = false
    throw Error('连接失败，请核对本机配置中的 token。')
  }
  const data = await r.json()
  if (!r.ok) throw Error(data.error || '请求失败')
  return data
}
function action(name, args = {}) {
  return api(name, { room: room.id, ...args })
}
function host(addr) {
  return addr.split(':')[0]
}
function memberName(addr) {
  if (addr === user) return '我'
  if (!addr) return ''
  const all = snapshot.members || []
  const base = (m) => {
    const title = m.name || m.role || m.title || ''
    return (
      (names[host(m.address)] || host(m.address)) +
      ' - ' +
      (title === m.address ||
      title === m.address.slice(m.address.indexOf(':') + 1) ||
      /^[\da-f-]{30,}$/i.test(title)
        ? '尚未分工'
        : title || '尚未分工')
    )
  }
  const m = all.find((m) => m.address === addr)
  if (!m) return names[host(addr)] || '助手'
  const matches = all.filter((x) => base(x) === base(m)),
    i = matches.indexOf(m)
  return base(m) + (i > 0 ? '（' + (i + 1) + '）' : '')
}
function picker(list, labelFn, valueFn) {
  const select = el('select')
  for (const x of list) {
    const opt = el('option', labelFn(x))
    opt.value = valueFn(x)
    select.append(opt)
  }
  return select
}
function field(title, control) {
  const node = el('label', title)
  control.setAttribute('aria-label', title)
  node.append(control)
  return node
}
function modal(title) {
  dialogVersion++
  $('dialog-title').textContent = title
  $('dialog-body').replaceChildren()
  if (!$('dialog').open) $('dialog').showModal()
  return $('dialog-body')
}
function close() {
  if ($('dialog').open) $('dialog').close()
}
function setView(next) {
  view = next
  $('chat-tab').setAttribute('aria-pressed', view === 'chat')
  $('board-tab').setAttribute('aria-pressed', view === 'board')
  $('chat').hidden = !room || view !== 'chat'
  $('board').hidden = !room || view !== 'board'
}
function sidebar() {
  $('rooms').replaceChildren(
    ...rooms.map((r) => {
      const b = button(r.project, () => openRoom(r))
      b.setAttribute('aria-current', r.id === room?.id)
      return b
    }),
  )
  $('members').replaceChildren(
    ...(snapshot.members || [])
      .filter((m) => m.address !== user)
      .map((m) => {
        const b = button(memberName(m.address), () => {
          setView('chat')
          toggle(m.address)
          $('sidebar').classList.remove('open')
          $('body').focus()
        })
        b.setAttribute('aria-pressed', mentions.has(m.address))
        const row = el('div', undefined, 'member-row')
        row.append(b, stopButton(m.address))
        return row
      }),
  )
}
const stopLabels = {stopping: '正在停止', stopped: '已停止生成', finished: '已经答完', idle: '当前没有生成',
  unknown: '待核对，请查看原聊天', manual: '请到原 App 的这条聊天点停止', busy: '正在处理另一次停止请求',
  unmatched: '当前处理的是其他工作或无法确认归属'}
const stopping = new Set()
function stopButton(target, task) {
  const key = room.id + '/' + target
  const label = task ? '停止该助手生成' : '停止生成'
  const b = button(task ? label : '■', async () => {
    if (stopping.has(key)) return
    const rev = epoch
    const resultLine = el('span', '正在停止', 'stop-result')
    resultLine.setAttribute('role', 'status')
    const parent = task ? $('dialog-body') : $('notice').parentElement
    parent.querySelector('.stop-result')?.remove()
    if (task) parent.append(resultLine)
    else $('notice').after(resultLine)
    stopping.add(key)
    b.disabled = true
    try {
      const r = await action('stop', {request: crypto.randomUUID(), ...(task ? {task} : {target})})
      if (rev === epoch) resultLine.textContent = memberName(target) + ' · ' + (stopLabels[r.status] || '待核对') + (r.detail ? ' · ' + r.detail : '')
      else resultLine.remove()
    } catch (error) {
      resultLine.textContent = '待核对，请查看原聊天'
      throw error
    } finally {
      stopping.delete(key)
      b.disabled = false
      if (rev === epoch) await refresh()
    }
  }, 'stop-button')
  b.title = '停止' + memberName(target) + '当前的回答'
  b.setAttribute('aria-label', task ? label : '停止生成 · ' + memberName(target))
  b.disabled = stopping.has(key)
  return b
}
function toggle(addr) {
  if (mentions.has(addr)) mentions.delete(addr)
  else mentions.add(addr)
  composeState()
}
function composeState() {
  $('to').textContent = mentions.size
    ? [...mentions].map(memberName).join('、') + ' · 房间成员可见'
    : '房间成员可见'
  $('quote').replaceChildren()
  if (quote)
    $('quote').append(
      '继续问 ' + memberName(quote.sender) + ' ',
      button('取消引用', () => {
        quote = null
        composeState()
      }),
    )
  sidebar()
}
async function connect() {
  const data = await api('workspaces')
  sessionStorage.setItem('harnessroom.token', token)
  workspaces = data.items
  hosts = data.hosts
  $('login').hidden = true
  $('app').hidden = false
  const params = new URLSearchParams(location.search)
  const wanted = [params.get('project'), workspace, data.default].find(id => workspaces.some(w => w.id === id))
  await switchProject(wanted || workspaces[0]?.id || '', location.hash.slice(1))
}
async function switchProject(id, preferredRoom) {
  const rev = ++switching
  workspace = id
  sessionStorage.setItem('harnessroom.workspace', id)
  rooms = []
  await openRoom(null)
  if (rev !== switching) return
  $('workspace').replaceChildren(...workspaces.map(w => {
    const opt = el('option', workspaces.some(x => x.id !== w.id && x.name === w.name) ? w.name + ' · ' + w.path : w.name)
    opt.value = w.id
    opt.title = w.path
    return opt
  }))
  const add = el('option', '＋ 添加项目')
  add.value = 'add'
  $('workspace').append(add)
  $('workspace').value = id || 'add'
  $('manage-project').textContent = id ? '项目设置' : '添加项目'
  $('empty').querySelector('h2').textContent = id ? '还没有房间' : '还没有项目'
  $('first-room').textContent = id ? '新建房间' : '添加项目'
  $('new-room').disabled = !id
  sidebar()
  if (!id) return
  const data = await api('rooms')
  if (rev !== switching) return
  rooms = data.rooms
  await openRoom(rooms.find(r => r.id === preferredRoom) || rooms[0] || null)
}
async function openRoom(next) {
  if (room) drafts.set(room.id, { text: $('body').value, mentions: [...mentions], quote })
  epoch++
  room = next
  snapshot = {}
  items = []
  states = []
  pendingRequest = null
  $('notice').parentElement.querySelector('.stop-result')?.remove()
  $('sidebar').classList.remove('open')
  report()
  close()
  $('title').textContent = room?.project || '房间'
  $('empty').hidden = !!room
  $('member-section').hidden = !room
  for (const id of ['search', 'invite', 'chat-tab', 'board-tab']) $(id).disabled = !room
  const d = drafts.get(room?.id) || {}
  mentions = new Set(d.mentions || [])
  quote = d.quote || null
  $('body').value = d.text || ''
  const url = new URL(location.href)
  if (workspace) url.searchParams.set('project', workspace)
  else url.searchParams.delete('project')
  url.hash = room?.id || ''
  history.replaceState(null, '', url)
  setView(view)
  composeState()
  $('messages').replaceChildren()
  $('columns').replaceChildren()
  $('plans').replaceChildren()
  if (room) await refresh(true)
}
async function refresh(initial = false) {
  if (!room || (!initial && refreshing)) return
  const rev = epoch
  refreshing = true
  try {
    let first = initial
    do {
      const query =
        first || !items.length ? {} : { after: items.at(-1).sequence, visible_from: items[0].sequence }
      const data = await action('snapshot', query)
      if (rev !== epoch) return
      const previous = items.length,
        stateChanged = JSON.stringify(states) !== JSON.stringify(data.states)
      const namesChanged = JSON.stringify(snapshot.members) !== JSON.stringify(data.members)
      const tasksChanged = JSON.stringify(snapshot.tasks) !== JSON.stringify(data.tasks)
        || JSON.stringify(snapshot.plans) !== JSON.stringify(data.plans)
      const atEnd = $('feed').scrollHeight - $('feed').scrollTop - $('feed').clientHeight < 70
      if (!('after' in query)) {
        older = data.more
        items = data.messages
      } else items.push(...data.messages)
      snapshot = data
      states = data.states
      if (first || namesChanged) composeState()
      if (first || stateChanged || namesChanged || items.length !== previous) {
        renderFeed()
        if (first || atEnd) $('feed').scrollTop = $('feed').scrollHeight
      }
      if (first || tasksChanged || stateChanged || namesChanged) renderBoard()
      if (!('after' in query) || !data.more) break
      first = false
    } while (rev === epoch)
    if ($('notice').dataset.offline) {
      delete $('notice').dataset.offline
      report()
    }
  } finally {
    refreshing = false
  }
}
function thread(id) {
  return action('thread', { message: id }).then((rows) => {
    const body = modal('原问题和回复')
    for (const m of rows) body.append(messageRow(m, false))
  })
}
function messageRow(m, actions = true) {
  if (m.kind === 'join') {
    const target =
      m.target || (snapshot.members || []).find((x) => m.body.endsWith('(' + x.address + ')'))?.address
    return el(
      'div',
      target ? memberName(m.sender) + ' 邀请了 ' + memberName(target) : '有新成员加入',
      'join',
    )
  }
  const box = el('article', undefined, 'msg' + (m.sender === user ? ' mine' : ''))
  box.dataset.message = m.id
  const to = (m.deliveries || []).map((d) => memberName(d.target))
  const types = { dispatch: '派任务', delivery: '交付结果', update: '进度',
    plan_request: '安排任务', plan_results: '成果已齐', plan_summary: '最终汇总' }
  box.append(
    el(
      'div',
      memberName(m.sender) +
        (to.length ? ' → ' + to.join('、') : '') +
        (types[m.kind] ? ' · ' + types[m.kind] : ''),
      'who',
    ),
  )
  if (actions && m.reply_to) box.append(button('↳ 查看原问题', () => thread(m.reply_to), 'threadlink'))
  box.append(el('div', m.body, 'text'))
  const deliveryStates = states.filter((s) => s.message === m.id)
  for (const s of deliveryStates) {
    if (s.stopped) {
      box.append(el('div', memberName(s.target) + ' · 已停止生成', 'meta'))
      continue
    }
    const issue = s.reply_error || s.error
    const awaitingReply = s.web_input && s.status === 'sent' && !s.reply
    if (issue || s.status !== 'sent' || awaitingReply) {
      const hints = {
        pending: '等待送达',
        waiting: '助手正忙',
        submitting: '正在发送',
        sent: '等候答复',
        uncertain: '请在原聊天核对',
        failed: '没有送达',
      }
      const nativeError = issue && /[a-z]{4}/i.test(issue) && !/[\u3400-\u9fff]/.test(issue)
      let summary = nativeError
        ? hints[s.status] || '请在原聊天核对'
        : issue || hints[s.status] || s.status
      if (issue?.includes('active writer')) summary = '原聊天正被占用，可等它空闲或选另一个聊天'
      box.append(el('div', memberName(s.target) + ' · ' + summary, 'meta'))
      if (nativeError) {
        const details = el('details', undefined, 'meta')
        details.append(el('summary', '查看原因'), el('span', issue))
        box.append(details)
      }
      if (s.reply_error && !s.reply && actions)
        box.append(
          button(
            '重新读取答复',
            async () => {
              await action('reread', { message: m.id, target: s.target })
              await refresh()
            },
            'quiet',
          ),
        )
      if (['failed', 'waiting'].includes(s.status) && actions)
        box.append(
          button(
            '重试',
            async () => {
              await action('retry', { message: m.id, target: s.target })
              await refresh()
            },
            'quiet',
          ),
        )
    }
  }
  if (actions && m.sender !== user)
    box.append(
      button(
        '继续问',
        () => {
          mentions = new Set([m.sender])
          quote = m
          composeState()
          $('body').focus()
        },
        'quiet',
      ),
    )
  return box
}
function renderFeed() {
  $('older').hidden = !older
  $('messages').replaceChildren(...items.map((m) => messageRow(m)))
  if (!items.length) $('messages').append(el('p', '还没有房间消息', 'hint'))
}
const outcomes = { complete: '完成', blocked: '遇到困难', failed: '失败', cancelled: '已取消' }
function taskState(t) {
  const s = t.status
  return s === 'pending' ? 0 : s === 'assigned' ? 1 : 2
}
function renderBoard() {
  const tasks = snapshot.tasks || []
  const planned = new Set((snapshot.plans || []).flatMap(p => p.steps.map(s => s.task)))
  $('plans').replaceChildren(...(snapshot.plans || []).map(planCard))
  $('columns').replaceChildren(
    ...['等待送达', '已送达', '已有结果'].map((name, i) => {
      const col = el('section', undefined, 'col'),
        group = tasks.filter((t) => !planned.has(t.id) && taskState(t) === i)
      const h = el('h2', name)
      h.append(el('small', group.length))
      col.append(h)
      for (const t of group) {
        const b = button('', () => taskDetail(t), 'card')
        b.append(el('b', t.requirements.trim().split('\n')[0]), el('span', memberName(t.target), 'meta'))
        if (t.outcome) b.append(el('span', outcomes[t.outcome], 'meta'))
        if (t.assignment_status === 'failed') b.append(el('span', '任务没送到', 'meta'))
        if (t.status === 'delivery_pending')
          b.append(el('span', t.return_status === 'failed' ? '结果没送到' : '结果等待送达', 'meta'))
        col.append(b)
      }
      return col
    }),
  )
  $('columns').hidden = !!snapshot.plans?.length && tasks.every(t => planned.has(t.id))
}

function planCard(p) {
  const card = el('section', undefined, 'plan-card')
  card.append(el('h2', p.goal), el('span', p.error || p.state, 'meta'))
  if (p.git) card.append(el('p', p.git.note || (p.git.landed ? '已合入 ' : '交付到 ') + p.git.branch +
    (p.git.landed ? ' · ' + p.git.landed.slice(0, 10) : ''), 'meta'))
  if (p.summary) card.append(el('p', p.summary))
  for (const s of p.steps) {
    const waiting = s.waiting.map(k => p.steps.find(n => n.key === k).role)
    const status = (s.retired && '已换用新版') || s.error || s.send_error || outcomes[s.outcome] || (s.task ? (s.sent === 'sent' ? '已送达' : '等待送达')
      : waiting.length ? '等' + waiting.join('、') : s.source || (s.target ? '等指定助手' : '正在安排'))
    const row = button('', () => showPlanStep(p, s), 'card')
    row.append(el('b', s.role), el('span', s.worker ? memberName(s.worker) : s.hosts.map(h => names[h] || h).join(' / '), 'meta'),
      el('span', status, 'meta'))
    card.append(row)
  }
  return card
}

function showPlanStep(p, s) {
  const body = modal(s.role)
  body.append(el('p', s.requirements), el('p', [s.reason, s.source].filter(Boolean).join(' · '), 'meta'))
  if (s.folder) body.append(el('p', s.folder, 'meta'))
  if (s.revision) body.append(el('p', s.revision, 'meta'))
  if (s.changed_files) {
    const changes = el('details')
    changes.append(el('summary', '查看改动'), el('pre', s.changed_files))
    changes.append(button('查看差异', async () => {
      const diff = await action('changes', {task:s.task})
      modal('代码差异').append(el('pre', diff))
    }))
    body.append(changes)
  }
  for (const k of s.depends) {
    const parent = p.steps.find(x => x.key === k)
    body.append(button('前置 · ' + parent.role, () => showPlanStep(p, parent)))
  }
  const assigned = snapshot.tasks.find(t => t.id === s.task)
  if (assigned) body.append(button('查看交付与消息', () => taskDetail(assigned)))
  if (s.kind === 'code' && s.outcome === 'complete' && !p.final_prompt && !p.git?.landed) {
    body.append(button('补交新版', () => {
      const form = modal('补交新版'), requirements = el('textarea')
      requirements.required = true
      submitForm(form, [field('还要改什么', requirements)], '安排补交', async () => {
        await action('revise-step', {plan:p.id, key:s.key, changes:{requirements:requirements.value}})
        close()
        await refresh()
      })
    }))
  }
  if (s.error || s.send_error) body.append(el('p', s.error || s.send_error, 'error'))
  if (!s.task || ['blocked','failed','cancelled'].includes(s.outcome)) {
    const candidates = (snapshot.members || []).filter(m => m.address !== p.owner && m.address !== user &&
      (!s.required_harness || host(m.address) === s.required_harness))
    const who = picker([{address:''}, ...candidates], m => m.address ? memberName(m.address) : '自动选人', m => m.address)
    who.value = s.target || ''
    const deps = el('fieldset'), boxes = []
    deps.append(el('legend', '等哪些任务'))
    for (const n of p.steps.filter(n => n.key !== s.key)) {
      const box = el('input')
      box.type = 'checkbox'
      box.checked = s.depends.includes(n.key)
      boxes.push([n.key, box])
      deps.append(field(n.role, box))
    }
    submitForm(body, [field('负责人', who), deps], s.error || s.outcome ? '重新安排' : '保存调整', async () => {
      await action('revise-step', {plan:p.id, key:s.key, changes:{target:who.value, depends:boxes.filter(([,b]) => b.checked).map(([k]) => k)}})
      close()
      await refresh()
    })
  }
}

async function arrange() {
  const body = modal('安排任务'), goal = el('textarea')
  const who = picker(snapshot.members.filter(m => m.address !== user), m => memberName(m.address), m => m.address)
  who.value = room.owner
  goal.required = true
  const branches = await action('branches')
  const target = picker(['', ...branches], name => name || '仅交付任务结果', name => name)
  const fields = [field('总目标', goal), field('协调助手', who)]
  if (branches.length) fields.push(field('合入本地分支', target))
  const request = crypto.randomUUID()
  submitForm(body, fields, '开始安排', async () => {
    await action('arrange', {goal:goal.value, sender:who.value, request, branch:target.value})
    close()
    await refresh()
  })
  goal.focus()
}
function taskDetail(t) {
  const node = modal('任务详情'),
    dl = el('dl', '', 'detail')
  if (t.via_web) node.append(el('p', '由你在网页发起', 'hint'))
  for (const [k, v] of [
    ['要做什么', t.requirements],
    ['谁来做', memberName(t.target)],
    ['结果发给谁', memberName(t.sender)],
    ['补充说明', t.context],
    ['结果', outcomes[t.outcome]],
    ['答复', t.result],
    ['怎么验证的', t.verified],
  ])
    if (v) dl.append(el('dt', k), el('dd', v))
  for (const path of t.artifacts || []) {
    const entry = el('dd', path)
    entry.append(button('复制路径', () => navigator.clipboard.writeText(path)))
    dl.append(el('dt', '成果位置'), entry)
  }
  node.append(
    dl,
    stopButton(t.target, t.id),
    button('相关消息', async () => {
      const rows = await action('task-messages', { task: t.id })
      const body = modal('相关消息')
      for (const m of rows) body.append(messageRow(m))
    }),
  )
  for (const [id, status, error] of [
    [t.assignment, t.assignment_status, t.assignment_error],
    [t.delivery, t.return_status, t.return_error],
  ]) {
    if (error) node.append(el('p', error, 'error'))
    if (['failed', 'waiting'].includes(status))
      node.append(
        button('重试', async () => {
          await action('retry', { message: id })
          close()
          await refresh()
        }),
      )
  }
}
function submitForm(node, fields, title, fn) {
  const form = el('form', '', 'stack'),
    submit = el('button', title, 'primary')
  submit.type = 'submit'
  form.append(...fields, submit)
  node.append(form)
  form.onsubmit = (e) => {
    e.preventDefault()
    submit.disabled = true
    run(async () => {
      try {
        await fn()
      } finally {
        submit.disabled = false
      }
    })
  }
  return form
}
function nativeSelect(node, create) {
  const app = picker(
      hosts,
      (x) => names[x] || x,
      (x) => x,
    ),
    session = el('select'),
    search = el('input'),
    alias = el('input'),
    title = el('input'),
    goal = el('textarea')
  const mode = picker(['已有聊天','新建聊天'], x => x, x => x)
  const newTitle = el('input')
  const newField = field('聊天名称', newTitle)
  const existingField = field(create ? '由哪个聊天发起' : '邀请哪个聊天', session)
  newField.hidden = true
  title.required = true
  session.required = true
  const formFields = create ? [field('房间名', title), field('目标', goal)] : []
  search.type = 'search'
  const searchField = field('找聊天', search)
  formFields.push(
    field('选择 App', app),
    field('聊天', mode),
    searchField,
    existingField, newField,
  )
  if (!create) formFields.push(field('它负责什么（可选）', alias))
  let version = 0
  let options = []
  function filterSessions() {
    const current = session.value
    const needle = search.value.trim().toLowerCase()
    const shown = options.filter((opt) => opt.textContent.toLowerCase().includes(needle))
    session.replaceChildren(...shown)
    if (shown.some((opt) => opt.value === current)) session.value = current
    session.disabled = !shown.length
  }
  search.oninput = filterSessions
  const load = async () => {
    const v = ++version
    search.value = ''
    searchField.hidden = true
    options = []
    session.replaceChildren()
    session.disabled = true
    if (mode.value === '新建聊天') return
    let rows
    try {
      rows = await api('sessions', { harness: app.value })
    } catch (error) {
      if (v === version) throw error
      return
    }
    if (v !== version) return
    const counts = new Map()
    options = rows.map((r) => {
      const label =
        (names[app.value] || app.value) +
        ' - ' +
        (r.title && r.title !== r.session && r.title !== r.address ? r.title : '未命名聊天')
      const n = (counts.get(label) || 0) + 1
      counts.set(label, n)
      const opt = el('option', label + (n > 1 ? '（' + n + '）' : ''))
      opt.value = r.address
      return opt
    })
    searchField.hidden = options.length < 2
    filterSessions()
  }
  let signature, request
  app.onchange = () => run(load)
  mode.onchange = () => {
    const fresh = mode.value === '新建聊天'
    newField.hidden = !fresh
    existingField.hidden = fresh
    newTitle.required = fresh
    run(load)
  }
  submitForm(node, formFields, create ? '建房' : '邀请', async () => {
    const rev = dialogVersion, currentRoom = room?.id, selectedWorkspace = workspace
    let address = session.value, notice = ''
    if (mode.value === '新建聊天') {
      const title = newTitle.value.trim()
      const key = JSON.stringify([workspace, app.value, title])
      if (key !== signature) {
        signature = key
        request = sessionStorage.getItem('harnessroom.new:' + key) || crypto.randomUUID()
        sessionStorage.setItem('harnessroom.new:' + key, request)
      }
      const created = await api('new-chat', { harness: app.value, title, request })
      if (rev !== dialogVersion) return
      address = created.address
      if (created.group.status !== 'grouped') notice = created.group.detail + ' 可在项目设置中点「帮我归组」。'
      if (created.warning) notice = [notice, created.warning].filter(Boolean).join(' ')
    }
    if (!address) throw Error('请先选择一个原生聊天。')
    if (create) {
      const added = await api('create', {
        name: title.value.trim(),
        goal: goal.value.trim(),
        owner: address,
      })
      if (rev !== dialogVersion || workspace !== selectedWorkspace) return
      const result = await api('rooms')
      if (rev !== dialogVersion) return
      rooms = result.rooms
      await openRoom(added)
    } else {
      await api('invite', { room: currentRoom, target: address, name: alias.value })
      if (rev !== dialogVersion) return
      close()
      await refresh()
    }
    if (signature) sessionStorage.removeItem('harnessroom.new:' + signature)
    if (notice && workspace === selectedWorkspace) report(notice)
  })
  run(load)
}
function assign() {
  const ms = snapshot.members.filter((m) => m.address !== user)
  if (ms.length < 2) throw Error('先邀请另一位助手，再派任务。')
  const body = modal('派任务'),
    text = el('textarea'),
    who = picker(
      ms,
      (m) => memberName(m.address),
      (m) => m.address,
    ),
    sender = picker(
      ms,
      (m) => memberName(m.address),
      (m) => m.address,
    )
  sender.value = room.owner
  who.value = ms.find((m) => m.address !== sender.value).address
  text.required = true
  submitForm(
    body,
    [field('要做什么', text), field('谁来做', who), field('结果发给谁', sender)],
    '派任务',
    async () => {
      if (who.value === sender.value) throw Error('请选择另一位助手接收结果。')
      const member = ms.find((m) => m.address === who.value)
      await action('dispatch', {
        sender: sender.value,
        target: who.value,
        role: member.name || member.role || member.title,
        text: text.value,
      })
      close()
      await refresh()
    },
  )
}
function showSearch() {
  const body = modal('搜索房间'),
    input = el('input'),
    authors = picker(
      [{ address: '', title: '所有成员' }, ...snapshot.members],
      (m) => (m.address ? memberName(m.address) : m.title),
      (m) => m.address,
    )
  input.required = true
  const results = el('div')
  submitForm(body, [field('关键词', input), field('发言人', authors)], '搜索', async () => {
    const rows = await action('search', { query: input.value, author: authors.value || null })
    results.replaceChildren(
      ...rows.map((m) => {
        const b = button(
          '',
          async () => {
            await thread(m.id)
            $('dialog-body').prepend(
              button('返回搜索结果', () => {
                const node = modal('搜索房间')
                node.append(form, results)
              }),
            )
          },
          'result',
        )
        b.append(el('span', memberName(m.sender), 'who'), el('span', m.snippet, 'text'))
        return b
      }),
    )
    if (!rows.length) results.append(el('p', '没有找到相关消息', 'hint'))
  })
  const form = body.firstChild
  body.append(results)
  input.focus()
}
function svg(tag, attrs = {}) {
  const n = document.createElementNS('http://www.w3.org/2000/svg', tag)
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v)
  return n
}
function activate(node, fn, label) {
  node.setAttribute('tabindex', '0')
  node.setAttribute('role', 'button')
  node.setAttribute('aria-label', label)
  node.onclick = () => run(fn)
  node.onkeydown = (e) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault()
      run(fn)
    }
  }
}
async function graph() {
  const body = modal('对话关系'),
    ver = dialogVersion
  const data = await action('relations')
  if (ver !== dialogVersion) return
  const ms = snapshot.members.filter((m) => m.address !== user),
    hs = [...new Set(ms.map((m) => host(m.address)))]
  const graph = svg('svg', {
    viewBox: '0 0 600 380',
    class: 'graph',
    'aria-label': '房间助手的对话关系',
  })
  const positions = Object.fromEntries(
    hs.map((h, i) => {
      const a = (2 * Math.PI * i) / hs.length - Math.PI / 2
      return [h, hs.length === 1 ? [300, 180] : [300 + 205 * Math.cos(a), 190 + 125 * Math.sin(a)]]
    }),
  )
  for (const [a, b] of data.pairs) {
    if (!positions[a] || !positions[b]) continue
    const [x, y] = positions[a],
      [u, v] = positions[b]
    const coords = { x1: x, y1: y, x2: u, y2: v }
    const g = svg('g')
    g.append(
      svg('rect', { x: (x + u) / 2 - 22, y: (y + v) / 2 - 22, width: 44, height: 44, fill: 'transparent' }),
      svg('line', { ...coords, class: 'link' }),
      svg('line', { ...coords, class: 'hit' }),
    )
    activate(g, () => edge(a, b), names[a] + ' 和 ' + names[b] + ' 的对话')
    graph.append(g)
  }
  for (const h of hs) {
    const [x, y] = positions[h],
      items = ms.filter((m) => host(m.address) === h)
    const g = svg('g')
    g.append(svg('circle', { cx: x, cy: y, r: 50 }))
    for (const [dy, value, size] of [
      [-3, names[h], 15],
      [
        15,
        items.length === 1
          ? memberName(items[0].address).split(' - ').slice(1).join(' - ')
          : items.length + ' 个分工',
        11,
      ],
    ]) {
      const t = svg('text', { x, y: y + dy, 'font-size': size })
      t.textContent = dy > 0 && value.length > 9 ? value.slice(0, 8) + '…' : value
      g.append(t)
    }
    activate(
      g,
      () => {
        const node = modal(names[h] + ' 的分工')
        for (const m of items) node.append(button(memberName(m.address), () => rename(m)))
      },
      names[h] + ' 的分工',
    )
    graph.append(g)
  }
  body.append(graph)
  if (!data.pairs.length) body.append(el('p', '两位助手直接聊过后，这里会出现连线。', 'hint'))
}
function rename(m) {
  const box = modal('修改分工'),
    i = el('input')
  i.required = true
  i.value = m.name || m.role || m.title || ''
  submitForm(box, [field('它负责什么', i)], '保存', async () => {
    await action('name', { target: m.address, name: i.value })
    close()
    await refresh()
  })
}
async function edge(a, b) {
  const node = modal(names[a] + ' 和 ' + names[b] + ' 的对话'),
    ver = dialogVersion
  const data = await action('relations', { pair: [a, b] })
  if (ver !== dialogVersion) return
  node.append(button('返回关系图', graph))
  for (const m of data.messages) {
    const record = el('article', undefined, 'edge-record')
    record.append(
      el('p', memberName(m.sender) + ' → ' + memberName(m.target), 'who'),
      el('p', m.body, 'text'),
      button('查看原消息', () => thread(m.id), 'quiet'),
    )
    node.append(record)
  }
}
$('close').onclick = close
$('dialog').addEventListener('close', () => {
  dialogVersion++
})
$('menu').onclick = () => $('sidebar').classList.toggle('open')
$('connect').onsubmit = (e) => {
  e.preventDefault()
  token = e.target.token.value.trim()
  connect().catch((err) => {
    $('login-error').textContent = err.message
  })
}
for (const id of ['new-room', 'first-room']) $(id).onclick = () =>
  workspace ? nativeSelect(modal('新建房间'), true) : addProject()
$('invite').onclick = () => nativeSelect(modal('邀请助手'), false)
$('assign').onclick = () => run(assign)
$('arrange').onclick = () => run(arrange)
$('search').onclick = showSearch
$('graph').onclick = () => run(graph)
$('chat-tab').onclick = () => setView('chat')
$('board-tab').onclick = () => {
  setView('board')
  renderBoard()
}
$('mention').onclick = () => {
  const body = modal('选助手')
  const filter = el('input')
  filter.type = 'search'
  body.append(field('找助手或分工', filter))
  const choices = el('div')
  body.append(choices)
  filter.oninput = () => {
    for (const label of choices.children)
      label.hidden = !label.textContent.toLowerCase().includes(filter.value.trim().toLowerCase())
  }
  for (const m of snapshot.members.filter((m) => m.address !== user)) {
    const i = el('input')
    i.type = 'checkbox'
    i.checked = mentions.has(m.address)
    i.onchange = () => toggle(m.address)
    const l = el('label', undefined, 'choice')
    l.append(i, memberName(m.address))
    choices.append(l)
  }
  body.append(button('完成', close, 'primary'))
}
$('older').onclick = () =>
  run(async () => {
    const rev = epoch
    const data = await action('snapshot', { before: items[0].sequence })
    if (rev !== epoch) return
    const h = $('feed').scrollHeight
    items.unshift(...data.messages)
    older = data.more
    renderFeed()
    $('feed').scrollTop += $('feed').scrollHeight - h
  })
$('composer').onsubmit = (e) => {
  e.preventDefault()
  if ($('send').disabled) return
  const text = $('body').value
  if (!text.trim()) return
  const rev = epoch,
    args = { targets: [...mentions], text, reply_to: quote?.id || null }
  const key = JSON.stringify(args)
  if (!pendingRequest || pendingRequest.key !== key) pendingRequest = { key, id: crypto.randomUUID() }
  $('send').disabled = true
  run(async () => {
    try {
      await action('send', { ...args, request: pendingRequest.id })
      if (rev !== epoch) return
      pendingRequest = null
      quote = null
      mentions.clear()
      $('body').value = ''
      composeState()
      report()
      await refresh()
      $('feed').scrollTop = $('feed').scrollHeight
    } finally {
      $('send').disabled = false
    }
  })
}
$('body').onkeydown = (e) => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault()
    $('composer').requestSubmit()
  }
}
function poll() {
  if (room && !document.hidden && !$('app').hidden)
    refresh().catch((e) => {
      $('notice').dataset.offline = '1'
      report(e.message)
    })
}
setInterval(poll, 2000)
document.addEventListener('visibilitychange', poll)
if (token)
  connect().catch((e) => {
    $('login').hidden = false
    $('login-error').textContent = e.message
  })
else $('login').hidden = false
