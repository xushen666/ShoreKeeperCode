const product = document.querySelector('#product');
const sidebar = document.querySelector('#sidebar');
const sidebarToggle = document.querySelector('#sidebar-toggle');
const layouts = document.querySelector('#layouts');
const views = document.querySelectorAll('[data-view]');
const palette = document.querySelector('#palette');
const commandSearch = document.querySelector('#command-search');
const commandList = document.querySelector('#command-list');
const commandEmpty = document.querySelector('#command-empty');
const narrow = matchMedia('(max-width: 799px)');
const composer = document.querySelector('#composer');
const message = document.querySelector('#message');
const slashMenu = document.querySelector('#slash-menu');
const slashOptions = document.querySelector('#slash-options');
const slashEmpty = document.querySelector('#slash-empty');
const composeError = document.querySelector('#compose-error');
const runState = document.querySelector('#run-state');
const keeperMotion = document.querySelector('#keeper-motion');
const keeperAvatar = document.querySelector('#keeper-avatar');
const motionSetting = document.querySelector('#motion');
const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
const keeperStill = keeperAvatar.getAttribute('src');
let motionPreference = null;
const approval = document.querySelector('#approval');
const workspaceSelect = document.querySelector('#workspace');
const sessionRecords = document.querySelector('#session-records');
const workspaceEmpty = document.querySelector('#workspace-empty');
const sessionData = {
  memory: { title: '核查记忆审核入口', run: 'run-016', state: '等待审批', tone: 'warning', draft: '', workspace: 'shorekeeper' },
  docs: { title: '梳理资料导入路径', run: 'run-015', state: '已完成', tone: 'success', draft: '', workspace: 'shorekeeper' },
};
const approvalDecisionKey = `shorekeeper:s8.6:${sessionData.memory.run}:approval`;
let currentSession = 'memory';
let currentView = 'work';
let newSessionNumber = 0;
let activeSlashCommand = null;

[...commandList.children].forEach((command, index) => {
  const option = command.cloneNode(true);
  option.id = `slash-command-${index + 1}`;
  option.tabIndex = -1;
  option.setAttribute('role', 'option');
  option.setAttribute('aria-selected', 'false');
  slashOptions.append(option);
});

function setSidebar(open) {
  if (!open && sidebar.contains(document.activeElement)) sidebarToggle.focus();
  sidebar.hidden = !open;
  sidebarToggle.setAttribute('aria-expanded', String(open));
}

function syncKeeperMotion() {
  const playing = motionPreference ?? !reducedMotion.matches;
  const source = playing ? 'assets/shorekeeper-idle.gif' : keeperStill;
  if (keeperAvatar.getAttribute('src') !== source) keeperAvatar.src = source;
  keeperMotion.setAttribute('aria-pressed', String(playing));
  keeperMotion.title = playing ? '暂停守岸人动画' : '播放守岸人动画';
  document.documentElement.dataset.motion = playing ? 'on' : 'off';
  motionSetting.checked = playing;
}

function syncNavigation() {
  sidebar.querySelectorAll('.nav-item').forEach(item => {
    const active = item.dataset.viewLink === currentView ||
      (currentView === 'work' && item.dataset.session === currentSession);
    if (active) item.setAttribute('aria-current', 'true');
    else item.removeAttribute('aria-current');
  });
}

function openView(name, focus = true) {
  currentView = name;
  views.forEach(view => {
    view.hidden = view.dataset.view !== name;
    if (!view.hidden && focus) view.querySelector('h1').focus();
  });
  if (narrow.matches) setSidebar(false);
  syncNavigation();
}

function renderRun() {
  const { title, run, state, tone } = sessionData[currentSession];
  document.querySelector('#work-title').textContent = title;
  document.querySelector('#run-id').textContent = run;
  runState.className = tone ? `state state-${tone}` : 'state';
  const dot = document.createElement('span');
  dot.className = 'status-dot';
  dot.setAttribute('aria-hidden', 'true');
  runState.replaceChildren(dot, document.createTextNode(state));
}

function openSession(name) {
  sessionData[currentSession].draft = message.value;
  currentSession = name;
  document.querySelectorAll('[data-thread]').forEach(thread => {
    thread.hidden = thread.dataset.thread !== name;
  });
  message.value = sessionData[name].draft;
  composeError.hidden = true;
  message.removeAttribute('aria-invalid');
  renderRun();
  openView('work');
}

function syncSessionRecords() {
  let hasRecords = false;
  for (const record of sessionRecords.children) {
    record.hidden = sessionData[record.dataset.session].workspace !== workspaceSelect.value;
    hasRecords ||= !record.hidden;
  }
  sessionRecords.hidden = !hasRecords;
  workspaceEmpty.hidden = hasRecords;
}

function startSession() {
  newSessionNumber += 1;
  const name = `new-${newSessionNumber}`;
  const workspace = currentView === 'sessions' ? workspaceSelect.value : sessionData[currentSession].workspace;
  sessionData[name] = { title: '新会话', run: `示例会话 ${newSessionNumber}`, state: '可输入', tone: '', draft: '', workspace };

  const thread = document.createElement('div');
  thread.dataset.thread = name;
  document.querySelector('#timeline').append(thread);

  const record = document.createElement('button');
  record.type = 'button';
  record.className = 'record';
  record.dataset.session = name;
  record.textContent = `新会话 ${newSessionNumber}`;
  sessionRecords.prepend(record);
  if (workspace === 'shorekeeper') {
    const workspaceTree = sidebar.querySelector('.workspace-tree');
    const navItem = record.cloneNode(true);
    navItem.className = 'nav-item';
    workspaceTree.querySelector('.workspace-sessions').prepend(navItem);
    workspaceTree.open = true;
  }
  syncSessionRecords();
  openSession(name);
  message.focus();
}

function showMemoryLevel(name, focus = false) {
  const level = document.querySelector(`[data-level='${name}']`);
  document.querySelectorAll('[data-level]').forEach(section => { section.hidden = section !== level; });
  document.querySelectorAll('.level-selector button').forEach(button => {
    button.setAttribute('aria-pressed', String(button.dataset.memory === name));
  });
  if (focus) {
    const heading = level.querySelector('h2');
    heading.tabIndex = -1;
    heading.focus();
  }
}

function showApprovalDecision(decision) {
  const decisions = {
    allow_once: { state: '已允许一次', tone: 'success' },
    always_allow: { state: '已选择始终允许', tone: 'success' },
    deny_once: { state: '已拒绝一次', tone: 'error' },
    always_deny: { state: '已选择始终拒绝', tone: 'error' },
  };
  const { state, tone } = decisions[decision];
  Object.assign(sessionData.memory, { state, tone });
  approval.hidden = true;
  renderRun();
}

function decideApproval(decision) {
  sessionStorage.setItem(approvalDecisionKey, decision);
  showApprovalDecision(decision);
  composeError.hidden = true;
  message.removeAttribute('aria-invalid');
  message.focus();
}

function decideCandidate(decision) {
  const result = document.querySelector('#candidate-result');
  document.querySelector('#candidate-actions').hidden = true;
  result.textContent = `示例候选的审核结果为「${decision}」。原型未修改记忆。`;
  result.hidden = false;
  result.tabIndex = -1;
  result.focus();
}

function filterList(container, query, empty) {
  const needle = query.trim().toLocaleLowerCase();
  let matches = 0;
  [...container.children].forEach(item => {
    const searchText = `${item.textContent} ${item.dataset.search ?? ''}`;
    item.hidden = !searchText.toLocaleLowerCase().includes(needle);
    if (!item.hidden) matches += 1;
  });
  empty.hidden = matches !== 0;
}

function highlightSlashCommand(option) {
  activeSlashCommand?.setAttribute('aria-selected', 'false');
  activeSlashCommand = option;
  if (option) {
    option.setAttribute('aria-selected', 'true');
    message.setAttribute('aria-activedescendant', option.id);
  } else {
    message.removeAttribute('aria-activedescendant');
  }
}

function closeSlashMenu() {
  slashMenu.hidden = true;
  highlightSlashCommand(null);
}

function fitSlashMenu() {
  if (slashMenu.hidden) return;
  const top = window.visualViewport?.offsetTop ?? 0;
  const room = composer.getBoundingClientRect().top - top - 16;
  slashMenu.style.setProperty('--slash-room', `${Math.max(0, room)}px`);
}

function syncSlashMenu() {
  const command = /^\/([^/\r\n]*)$/.exec(message.value);
  if (!command) {
    closeSlashMenu();
    return;
  }
  filterList(slashOptions, command[1], slashEmpty);
  slashMenu.hidden = false;
  fitSlashMenu();
  slashMenu.scrollTop = 0;
  highlightSlashCommand(slashOptions.querySelector('button:not([hidden])'));
}

function togglePalette() {
  if (palette.open) {
    palette.close();
    return;
  }
  closeSlashMenu();
  commandSearch.value = '';
  filterList(commandList, '', commandEmpty);
  palette.showModal();
  commandSearch.focus();
}

function showLayout(name, focus) {
  document.querySelectorAll('[data-wire]').forEach(block => { block.hidden = block.dataset.wire !== name; });
  document.querySelectorAll('[data-layout]').forEach(button => {
    button.setAttribute('aria-pressed', String(button.dataset.layout === name));
  });
  if (focus) document.querySelector('#layout-title').focus();
}

function route(focus) {
  const hash = location.hash.slice(1);
  const query = new URLSearchParams(location.search).get('variant')?.toLowerCase();
  const variant = /^layout-[abc]$/.test(hash) ? hash.slice(-1) : (!hash && /^[abc]$/.test(query) ? query : '');
  const alreadyComparing = !layouts.hidden;
  product.hidden = Boolean(variant);
  layouts.hidden = !variant;
  if (variant) showLayout(variant, focus && !alreadyComparing);
  else if (focus && alreadyComparing) document.querySelector('[data-mode="layouts"]').focus();
}

setSidebar(!narrow.matches);
const savedApprovalDecision = sessionStorage.getItem(approvalDecisionKey);
if (savedApprovalDecision !== null) showApprovalDecision(savedApprovalDecision);
narrow.addEventListener('change', event => setSidebar(!event.matches));
sidebarToggle.addEventListener('click', () => setSidebar(sidebar.hidden));
window.addEventListener('hashchange', () => route(true));
route(false);

document.querySelector('.skip-link').addEventListener('click', event => {
  event.preventDefault();
  document.querySelector(product.hidden ? '#layout-title' : '#main').focus();
});

document.addEventListener('click', event => {
  const item = event.target.closest('button, a');
  if (!item) return;
  if (slashOptions.contains(item)) {
    message.value = '';
    closeSlashMenu();
  }
  const data = item.dataset;
  if (data.mode) {
    location.hash = data.mode === 'layouts' ? 'layout-a' : 'product';
  }
  if ('command' in data) togglePalette();
  if (data.session || data.viewLink) {
    if (palette.open) palette.close();
    if (data.session) openSession(data.session);
    else {
      event.preventDefault();
      openView(data.viewLink);
    }
  }
  if (data.memory) showMemoryLevel(data.memory, !item.closest('.level-selector'));
  if (data.layout) location.hash = `layout-${data.layout}`;
  if (data.approval) decideApproval(data.approval);
  if (data.review) decideCandidate(data.review);
  if ('start' in data) {
    if (palette.open) palette.close();
    startSession();
  }
});

document.addEventListener('keydown', event => {
  const modified = event.ctrlKey || event.metaKey;
  const key = event.key.toLowerCase();
  if (modified && key === 'k' && !product.hidden) {
    event.preventDefault();
    togglePalette();
  }
  if (modified && key === 'b' && !product.hidden && !palette.open) {
    event.preventDefault();
    setSidebar(sidebar.hidden);
  }
  if (event.key === 'Escape' && narrow.matches && !sidebar.hidden && !palette.open) {
    setSidebar(false);
    sidebarToggle.focus();
  }
  if (!layouts.hidden && !modified && ['ArrowLeft', 'ArrowRight'].includes(event.key)) {
    event.preventDefault();
    const order = 'abc';
    const active = document.querySelector('[data-layout][aria-pressed="true"]').dataset.layout;
    const step = event.key === 'ArrowRight' ? 1 : -1;
    location.hash = `layout-${order[(order.indexOf(active) + step + order.length) % order.length]}`;
  }
});

message.addEventListener('input', event => {
  if (!event.isComposing) syncSlashMenu();
});
message.addEventListener('compositionend', syncSlashMenu);
message.addEventListener('blur', closeSlashMenu);
slashOptions.addEventListener('mousedown', event => {
  if (event.target.closest('button')) event.preventDefault();
});
document.addEventListener('pointerdown', event => {
  if (!slashMenu.hidden && !composer.contains(event.target)) closeSlashMenu();
});
window.addEventListener('resize', fitSlashMenu);
window.addEventListener('scroll', fitSlashMenu, { passive: true });
window.visualViewport?.addEventListener('resize', fitSlashMenu);

message.addEventListener('keydown', event => {
  if (event.isComposing) return;
  if (!slashMenu.hidden && !event.ctrlKey && !event.metaKey && !event.altKey && !event.shiftKey) {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeSlashMenu();
      return;
    }
    if (event.key === 'Enter' && activeSlashCommand) {
      event.preventDefault();
      activeSlashCommand.click();
      return;
    }
    if (['ArrowDown', 'ArrowUp'].includes(event.key) && activeSlashCommand) {
      event.preventDefault();
      const matches = [...slashOptions.querySelectorAll('button:not([hidden])')];
      const current = matches.indexOf(activeSlashCommand);
      const step = event.key === 'ArrowDown' ? 1 : -1;
      highlightSlashCommand(matches[(current + step + matches.length) % matches.length]);
      activeSlashCommand.scrollIntoView({ block: 'nearest' });
    }
  }
  if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
    event.preventDefault();
    composer.requestSubmit();
  }
});

composer.addEventListener('submit', event => {
  event.preventDefault();
  closeSlashMenu();
  const input = message.value.trim();
  composeError.hidden = Boolean(input);
  if (!input) {
    composeError.textContent = '请输入一条消息。';
    message.setAttribute('aria-invalid', 'true');
    message.focus();
    return;
  }
  if (currentSession === 'memory' && !approval.hidden) {
    composeError.textContent = '请先处理当前权限请求。输入的草稿已保留。';
    composeError.hidden = false;
    return;
  }
  message.removeAttribute('aria-invalid');
  const article = document.createElement('article');
  const paragraph = document.createElement('p');
  article.className = 'message user-message';
  article.setAttribute('aria-label', '用户消息');
  paragraph.textContent = input;
  article.append(paragraph);
  document.querySelector(`[data-thread='${currentSession}']`).append(article);
  sessionData[currentSession].state = '仅记录示例输入';
  sessionData[currentSession].tone = '';
  renderRun();
  message.value = '';
  message.focus();
});

commandSearch.addEventListener('input', () => {
  filterList(commandList, commandSearch.value, commandEmpty);
});
commandSearch.addEventListener('keydown', event => {
  if (event.key !== 'ArrowDown' && event.key !== 'Enter') return;
  const firstResult = commandList.querySelector('button:not([hidden])');
  if (!firstResult) return;
  event.preventDefault();
  if (event.key === 'Enter') firstResult.click();
  else firstResult.focus();
});

commandList.addEventListener('keydown', event => {
  if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return;
  const results = [...commandList.querySelectorAll('button:not([hidden])')];
  const current = results.indexOf(event.target);
  if (current === -1) return;
  event.preventDefault();
  const step = event.key === 'ArrowDown' ? 1 : -1;
  results[(current + step + results.length) % results.length].focus();
});

workspaceSelect.addEventListener('change', syncSessionRecords);
document.querySelector('#rag-search').addEventListener('input', event => {
  filterList(document.querySelector('#rag-records'), event.target.value, document.querySelector('#rag-empty'));
});
document.querySelector('#show-import').addEventListener('click', event => {
  const panel = document.querySelector('#rag-import');
  panel.hidden = !panel.hidden;
  event.currentTarget.setAttribute('aria-expanded', String(!panel.hidden));
});
document.querySelector('#theme').addEventListener('change', event => { document.documentElement.dataset.theme = event.target.value; });
motionSetting.addEventListener('change', () => {
  motionPreference = motionSetting.checked;
  syncKeeperMotion();
});
keeperMotion.addEventListener('click', () => {
  motionPreference = keeperMotion.getAttribute('aria-pressed') !== 'true';
  syncKeeperMotion();
});
reducedMotion.addEventListener('change', syncKeeperMotion);
syncKeeperMotion();
document.querySelector('#reset').addEventListener('click', () => {
  sessionStorage.removeItem(approvalDecisionKey);
  location.reload();
});
