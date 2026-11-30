'use strict'

const connectionLabels = { connected: '已连接', choose: '请选择项目', pending: '待连接' }
function hostPicker() {
  return picker(hosts, h => names[h] || h, h => h)
}
function projectName(w) {
  return w.name + ' · ' + w.path
}
function addProject() {
  const node = modal('添加项目')
  const path = el('input'), name = el('input'), checklist = el('fieldset')
  path.required = true
  name.placeholder = '默认用文件夹名'
  checklist.append(el('legend', '连接 App'))
  const checks = hosts.map(h => {
    const box = el('input')
    box.type = 'checkbox'
    const label = el('label', undefined, 'choice')
    label.append(box, names[h] || h)
    checklist.append(label)
    return [h, box]
  })
  const sources = el('details'), list = el('select'), app = hostPicker()
  sources.append(el('summary', '从原 App 选择文件夹'), field('App', app), list)
  list.setAttribute('aria-label', '原 App 的文件夹')
  const load = async () => {
    const host = app.value
    list.replaceChildren()
    const rows = await api('directories', {harness: host})
    if (host !== app.value) return
    list.append(el('option', '选择文件夹'), ...rows.map(r => {
      const option = el('option', r.label + ' · ' + r.project)
      option.value = r.project
      return option
    }))
  }
  sources.ontoggle = () => { if (sources.open && app.value) run(load) }
  app.onchange = () => run(load)
  list.onchange = () => { if (list.selectedIndex > 0) path.value = list.value }
  submitForm(node, [field('文件夹完整路径', path), sources, field('项目名称', name), checklist],
    '添加项目', async () => {
      const rev = dialogVersion
      const item = await api('register', { path: path.value.trim(), name: name.value.trim() })
      if (rev !== dialogVersion) return
      workspaces = (await api('workspaces')).items
      if (rev !== dialogVersion) return
      await switchProject(item.id)
      if (workspace === item.id) await manageProject(checks.filter(([,box]) => box.checked).map(([h]) => h))
    })
}

async function manageProject(start = []) {
  if (!workspace) return addProject()
  const w = workspaces.find(x => x.id === workspace)
  const node = modal(w.name), rev = dialogVersion
  node.append(el('p', w.path, 'folder-path'))
  const rows = await api('connections')
  if (rev !== dialogVersion) return
  for (const h of hosts) {
    const block = el('section', undefined, 'project-host')
    const row = el('div', undefined, 'project-host-line'), status = el('span'), detail = el('small')
    const candidates = el('div')
    detail.className = 'folder-path'
    const check = button(rows[h] ? '重新检查' : '连接', () => connectHost())
    async function connectHost(nativeId) {
      check.disabled = true
      status.textContent = '正在检查…'
      candidates.replaceChildren()
      try {
        const result = await api('connect-host', {workspace: w.id, harness: h, native_id: nativeId})
        if (rev !== dialogVersion) return
        render(result)
        if (result.choices?.length) {
          const select = picker(result.choices, (x) => x.name, (x) => x.id)
          const counts = new Map()
          for (const opt of select.options) {
            const title = opt.textContent
            const number = 1 + (counts.get(title) || 0)
            counts.set(title, number)
            if (number > 1) opt.textContent += ' (' + number + ')'
          }
          candidates.append(field('原 App 中的项目', select), button('使用此项目', () => connectHost(select.value)))
        }
      } finally {
        check.disabled = false
      }
    }
    function render(result) {
      status.textContent = connectionLabels[result?.status] || '未连接'
      detail.textContent = result?.detail || ''
      if (result) check.textContent = '重新检查'
    }
    render(rows[h])
    row.append(el('strong', names[h] || h), status, check)
    block.append(row, detail, candidates)
    node.append(block)
    if (start.includes(h)) run(connectHost)
  }
  node.append(button('选择已有聊天归组', groupDialog))
}

function groupDialog() {
  const node = modal('已有聊天归组'), rev = dialogVersion, app = hostPicker()
  const source = picker(workspaces, projectName, w => w.id), chat = el('select'), result = el('p')
  const all = el('option', '所有已登记的项目')
  all.value = '*'
  source.prepend(all)
  source.value = '*'
  result.setAttribute('role', 'status')
  const filter = el('input')
  filter.type = 'search'
  let version = 0, rows = []
  function show() {
    const needle = filter.value.toLowerCase().trim()
    const choices = rows.filter(row => (row.title + ' ' + (row.summary || '')).toLowerCase().includes(needle))
    chat.replaceChildren(el('option', choices.length ? '请选择聊天' : '没有找到聊天'))
    chat.options[0].value = ''
    choices.forEach((r, i) => {
      const duplicate = choices.some(x => x !== r && x.title === r.title)
      const name = r.title && r.title !== r.session ? r.title : '未命名聊天'
      const hint = duplicate ? ' · ' + [r.folder, r.summary?.slice(0, 38) || r.updated || ('第 ' + (i+1) + ' 条')].filter(Boolean).join(' · ') : ''
      const opt = el('option', name + hint)
      opt.value = r.address
      chat.append(opt)
    })
  }
  async function load() {
    const n = ++version
    rows = []
    result.textContent = ''
    show()
    let next
    try {
      next = await api('group-candidates', {workspace: source.value === '*' ? workspace : source.value,
        all_projects: source.value === '*', harness: app.value})
    } catch (error) {
      if (n === version && rev === dialogVersion && $('dialog').open) throw error
      return
    }
    if (n !== version) return
    rows = next
    show()
  }
  chat.required = true
  chat.onchange = () => {
    const detail = rows.find(row => row.address === chat.value)?.last_check
    result.textContent = detail ? '上次检查 · ' + detail : ''
  }
  app.onchange = source.onchange = () => run(load)
  filter.oninput = show
  submitForm(node, [field('App', app), field('在哪个文件夹找聊天', source), field('找聊天', filter),
    field('已有聊天', chat)], '帮我归组', async () => {
    const address = chat.value, title = chat.selectedOptions[0].textContent
    const n = ++version
    result.textContent = '正在核对原聊天…'
    const update = await api('group-chat', {address})
    if (n === version && chat.value === address)
      result.textContent = title + ' · ' + update.path + ' — ' + update.detail
  })
  node.append(result)
  run(load)
}

$('workspace').onchange = e => {
  if (e.target.value === 'add') {
    e.target.value = workspace || 'add'
    addProject()
  } else run(() => switchProject(e.target.value))
}
$('manage-project').onclick = () => run(manageProject)
