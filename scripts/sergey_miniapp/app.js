'use strict';
const tg = window.Telegram?.WebApp;
tg?.ready();
tg?.expand();
const qa = location.hostname === '127.0.0.1'
  ? new URLSearchParams(location.hash.slice(1)).get('qa') || sessionStorage.getItem('mini-qa')
  : null;
const auth = qa && location.hostname === '127.0.0.1' ? 'QA ' + qa : 'Telegram ' + (tg?.initData || '');
if (qa) {
  sessionStorage.setItem('mini-qa', qa);
  history.replaceState(null, '', location.pathname);
}
// The server authenticates the real operator before mapping a role in the separate test store.
const rehearsal = document.documentElement.hasAttribute('data-mirror');
const actor = rehearsal && sessionStorage.getItem('mirror-role')==='owner' ? 'owner' : 'sergey';
const screen = document.querySelector('#screen');
const back = document.querySelector('#back');
const home = document.querySelector('#home');
const pageTitle = document.querySelector('#page-title');
const draftMenu = document.querySelector('#draft-menu');
const draftMenuContent = document.querySelector('#draft-menu-content');
const notice = document.querySelector('#notice');
const releaseIndicator = document.querySelector('#published-release');
const draftCommands = ['reset_draft', 'keep_draft', 'discard_draft'];
let state, busy = false, scratchTimer, inputCache = new Map(), capture;
let noticeTimer, authorizationFailed = false;
let releaseVersion, releaseStatus = 'checking', releaseRequest = 0;
let poll = 0, pendingPoll = false;
const syncStatus = el('p', '', 'panel body-copy');
syncStatus.setAttribute('role','status');
syncStatus.hidden = true;
screen.before(syncStatus);
const titles = {tier:'Категория задачи',launch:'Подтверждение выпуска',consent:'Согласование',release:'Состав релиза',bundle:'Управление релизами',archive:'В архив?',manage:'Управление разработкой',root:'Меню разработки',draft:'Новая задача',draft_choice:'Создание задачи',leave_draft:'Выход из задачи',details:'Изменение описания',reset_draft:'Новый черновик',list:'Мои задачи',sergey_task:'Задача Сергея',card:'Задача',stand:'Результат',feedback:'Замечание',problem:'Сообщить о проблеме',created:'Задача создана'};
function el(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}
function tell(message, retry) {
  clearTimeout(noticeTimer);
  notice.replaceChildren(el('span', message));
  if (retry) {
    const button = el('button', 'Повторить');
    button.onclick = retry;
    notice.append(button);
  } else noticeTimer = setTimeout(() => { notice.hidden = true; }, 5500);
  notice.hidden = false;
}
async function request(path, data) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), path==='/api/state' ? 10000 : 50000);
  try {
    const response = await fetch(path, {
      method:data ? 'POST' : 'GET',
      headers:{Authorization:auth, ...(rehearsal ? {'X-Mirror-Role':actor} : {}), ...(data ? {'Content-Type':'application/json'} : {})},
      body:data ? JSON.stringify(data) : undefined, signal:controller.signal,
    });
    let result;
    try {
      result = await response.json();
    } catch {
      throw Object.assign(new Error('Сервер вернул неполный ответ. Повторите действие.'), {
        status:response.ok ? 502 : response.status,
      });
    }
    if (!response.ok) {
      throw Object.assign(new Error(result.error || 'Не удалось открыть экран.'), {status:response.status, body:result});
    }
    return result;
  } finally { clearTimeout(timeout); }
}
function showRelease() {
  if (releaseStatus === 'checking' && !releaseVersion) releaseIndicator.textContent = 'Проверяем текущий релиз…';
  else if (releaseStatus !== 'unavailable') releaseIndicator.textContent = 'Текущий релиз продукта · ' + releaseVersion;
  else releaseIndicator.textContent = releaseVersion
    ? 'Последняя проверенная версия · ' + releaseVersion + '. Сейчас проверка недоступна.'
    : 'Не удалось проверить текущий релиз.';
  const plan=screen.querySelector('[data-release-base]');
  if(plan){
    const changed=releaseVersion && plan.dataset.releaseBase!==releaseVersion;
    const warning=changed ? 'Текущий релиз изменился. Нужно сверить состав.'
      : releaseStatus==='unavailable' ? 'Не удалось сверить текущий релиз.' : '';
    plan.textContent=warning || plan.dataset.label;
    plan.className='status '+(warning?'decision':plan.dataset.status);
    const launch=screen.querySelector('[data-launch]');
    if(launch){
      launch.setAttribute('aria-disabled',String(Boolean(warning)));
      launch.disabled=busy||Boolean(warning);
    }
  }
}
async function refreshRelease() {
  const generation = ++releaseRequest;
  releaseStatus = 'checking';
  showRelease();
  try {
    const result = await request('/api/release');
    if (generation !== releaseRequest) return;
    releaseVersion = result.release_version;
    releaseStatus = 'confirmed';
  } catch {
    if (generation !== releaseRequest) return;
    releaseStatus = 'unavailable';
  }
  showRelease();
}
function remember() {
  const field = document.querySelector('textarea');
  if (field?.dataset.key) {
    inputCache.set(field.dataset.key, field.value);
    try {
      localStorage.setItem('tasks-input:' + field.dataset.key, field.value);
    } catch {
      // WebViews may disable device storage. Keep memory input and the server draft usable.
    }
  }
}
async function saveScratch() {
  clearTimeout(scratchTimer);
  const field = document.querySelector('textarea');
  const key = state?.input_key;
  if (!field || !key || state.dictating || field.value.length>4000) return;
  remember();
  await request('/api/action', {command:'scratch', input_key:key, version:state.version, text:field.value});
  const label = document.querySelector('.saved');
  if (label && field.isConnected && !capture && !state.dictating) label.textContent = field.value ? 'Черновик сохранён' : '';
}
function draftHint(field){
  if(state.dictating)return 'Расшифровываем запись. Текст появится в поле выше.';
  if(field.value.length>field.maxLength)return 'Сократите текст до 4000 символов.';
  return state.speech_status || (field.value?'Черновик сохранён':'');
}
function lockControls(){
  const pending=Boolean(state?.dictating);
  const locked=Boolean(busy || capture || pending);
  const voice=screen.querySelector('[data-microphone]');
  const recording=capture?.step==='recording';
  if(voice){
    voice.classList.toggle('recording',recording);
    voice.textContent=recording?'Остановить запись'
      : capture?.step==='permission'?'Подключаем микрофон…'
      : pending?'Расшифровываем…'
      : capture?'Обрабатываем…':'Записать голосом';
  }
  for(const button of document.querySelectorAll('button')){
    button.disabled=button.getAttribute('aria-disabled')==='true' ||
      (locked && !(recording && button===voice));
  }
  const field=screen.querySelector('textarea');
  if(field)field.disabled=locked;
  for(const input of screen.querySelectorAll('input[type=file]'))input.disabled=locked;
  const hint=screen.querySelector('.saved');
  if(hint){
    if(recording)hint.textContent='Идёт запись. Остановите её, чтобы проверить текст.';
    else if(capture?.step==='permission')hint.textContent='Разрешите доступ к микрофону.';
    else if(capture)hint.textContent='Обрабатываем запись или файл…';
    else if(field)hint.textContent=draftHint(field);
  }
  if(locked)draftMenu.open=false;
  draftMenu.inert=locked;
  if(tg?.isVersionAtLeast('6.1')){
    if(locked || back.hidden)tg.BackButton.hide();else tg.BackButton.show();
  }
}

async function upload(file,kind){
  if(busy || capture || state.dictating)return;
  if(!file?.size || file.size>15*1024*1024){
    render();
    return tell(file?.size?'Выберите файл до 15 МБ.':'Запись пуста. Попробуйте ещё раз.');
  }
  const {version,input_key}=state;
  const text=screen.querySelector('textarea')?.value || '';
  if(text.length>4000){render();return tell('Сократите текст до 4000 символов.');}
  capture={step:'reading'};
  lockControls();
  try{
    const data=await new Promise((resolve,reject)=>{
      const reader=new FileReader();
      reader.onerror=reader.onabort=reject;
      reader.onload=()=>resolve(reader.result.split(',')[1]);
      reader.readAsDataURL(file);
    });
    if(version!==state.version || input_key!==state.input_key)return tell('Экран изменился. Выберите файл ещё раз.');
    capture=null;
    await act(kind==='photo'?'attach':'dictate',{kind,text,data,input_key});
  }catch{
    tell('Не удалось прочитать файл. Попробуйте ещё раз.');
  }finally{
    capture=null;
    lockControls();
  }
}

function stopRecording(discard=false){
  if(!capture || capture.step==='reading')return;
  if(discard)capture.discard=true;
  if(capture.step!=='recording')return;
  capture.step='stopping';
  lockControls();
  clearTimeout(capture.timer);
  if(capture.recorder.state!=='inactive')capture.recorder.stop();
}

async function startRecording(){
  if(capture || busy || state.dictating)return;
  remember();
  clearTimeout(scratchTimer);
  const active={step:'permission',parts:[]};
  capture=active;
  lockControls();
  try{
    active.stream=await navigator.mediaDevices.getUserMedia({audio:true});
    if(active.discard || document.hidden)throw new Error();
    const recorder=new MediaRecorder(active.stream);
    active.recorder=recorder;
    recorder.ondataavailable=event=>{if(event.data.size)active.parts.push(event.data);};
    recorder.onerror=()=>{active.failed=true;stopRecording();};
    recorder.onstop=()=>{
      clearTimeout(active.timer);
      active.stream.getTracks().forEach(track=>track.stop());
      if(capture!==active)return;
      capture=null;
      if(active.discard || active.failed){
        render();
        tell('Запись прервана. Попробуйте ещё раз.');
        return;
      }
      upload(new Blob(active.parts,{type:recorder.mimeType}),'voice');
    };
    recorder.start();
    active.step='recording';
    active.timer=setTimeout(()=>stopRecording(),179000);
    lockControls();
    notice.hidden=true;
  }catch{
    active.stream?.getTracks().forEach(track=>track.stop());
    capture=null;
    render();
    tell('Запись недоступна. Прикрепите аудиофайл или напишите текст.');
  }
}
async function act(command, extra = {}, retryPayload) {
  if (busy || !state || capture || state.dictating) return;
  busy = true;
  lockControls();
  remember();
  clearTimeout(scratchTimer);
  const payload = retryPayload || {id:crypto.randomUUID(), version:state.version, command, ...extra,
    ...(draftCommands.includes(command) ? {draft_key:state.draft_key} : {}),
    ...(command === 'confirm' ? {release_version:releaseVersion} : {})};
  const oldKey = draftCommands.includes(payload.command) ? payload.draft_key : state.input_key;
  const pendingLabel=command.startsWith('include:')
    ? document.getElementById('options-'+command.slice(8))?.closest('.task-entry')?.querySelector('.decision-mark') || screen.querySelector('.release-card .status')
    : command==='review_bundle'?screen.querySelector('.release-card .status'):null;
  const previousLabel=pendingLabel?.textContent;
  if(pendingLabel)pendingLabel.textContent=command==='review_bundle'?'Подтверждаем состав…':'Ожидайте…';
  let submitted = false;
  try {
    if (payload.command === 'dictate') notice.hidden=true;
    if (payload.command === 'confirm') tell('Проверяем текущий релиз…');
    if (!retryPayload && !['input','dictate'].includes(command)) await saveScratch();
    submitted = true;
    const result = await request('/api/action', payload);
    if (payload.command === 'confirm') {
      releaseRequest++;
      releaseVersion = payload.release_version;
      releaseStatus = 'confirmed';
    }
    if ((payload.command === 'input' || payload.command === 'cancel' || payload.command.startsWith('clarify:')
        || draftCommands.includes(payload.command)) && oldKey) {
      try { localStorage.removeItem('tasks-input:' + oldKey); localStorage.removeItem('tasks-input:'+oldKey+':speech'); } catch {}
      inputCache.delete(oldKey);
    }
    notice.hidden = true;
    syncStatus.hidden=true;
    showState(result);
  } catch (error) {
    if (error.body?.release_version) {
      releaseRequest++;
      releaseVersion = error.body.release_version;
      releaseStatus = 'confirmed';
      showRelease();
      tell(error.message);
    } else if ([400,401,403,409].includes(error.status)) {
      if (error.status === 409) await refresh(true);
      tell(error.message);
    } else {
      if (error.body?.release_unavailable) {
        releaseRequest++;
        releaseStatus = 'unavailable';
        showRelease();
      }
      const message = error.status ? error.message : 'Не удалось связаться с сервером. Повторите действие.';
      tell(message, () => act(command, extra, submitted ? payload : undefined));
    }
  } finally {
    if(pendingLabel?.isConnected)pendingLabel.textContent=previousLabel;
    busy = false;
    lockControls();
  }
}
function actionButton(label, command, variant = 'primary') {
  const button = el('button', label, 'action ' + variant);
  button.onclick = () => {
    draftMenu.open = false;
    if(command==='stand'||command==='bundle_stand'){
      const preview=command==='stand'?state.task?.preview:state.preview;
      if(!preview){
        tell('Ссылка на стенд пока недоступна. Обновляю карточку…');
        refresh(true);
        return;
      }
      if(tg?.isVersionAtLeast('6.1'))tg.openLink(preview);
      else window.open(preview,'_blank','noopener');
    }else act(command);
  };
  return button;
}
function status(task) {
  const label = task.label.replace(/^[^А-ЯA-Z]+/u, '').replace(/ (?:в|по) Linear/g,'');
  return el('span', label, 'status ' + task.stage);
}
function field(parent, label, value) {
  const section = el('div', undefined, 'field');
  section.append(el('span', label, 'field-label'), el('p', value));
  parent.append(section);
}
function bugDetails(panel, report) {
  field(panel, 'Где возникает', report.path);
  const section=el('div', undefined, 'field');
  const steps=el('ol', undefined, 'repro-steps');
  for(const step of report.steps)steps.append(el('li',step));
  section.append(el('span','Как воспроизвести','field-label'),steps);
  panel.append(section);
  field(panel, 'Фактически', report.actual);
  field(panel, 'Ожидается', report.expected);
  field(panel, 'Что исправить', report.change);
}
// Format historical descriptions for display only. Preserve the signed task and its links.
function cardCopy(value) {
  return value.split('\n').filter(line => !/^(?:Базовый HEAD:|Общая очередь выключена, release=|Разрешены реализация и закрытый Railway preview)/i.test(line))
    .join('\n').replace(/на стенде Railway|на Railway/gi,'на тестовом стенде')
    .replace(/Railway/gi,'тестовый стенд');
}
function standHelp(address){
  const help=el('details',undefined,'stand-help');
  help.append(el('summary','Если стенд не открылся'));
  help.append(el('p','Стенд закрыт паролем. Если вы видите пустое окно, откройте ссылку в браузере и войдите с данными стенда.','hint'));
  const link=el('a',address);
  link.href=address;
  link.target='_blank';
  link.rel='noopener noreferrer';
  help.append(link);
  return help;
}
function hasStandHelp(address){
  if(rehearsal || !address)return false;
  try{
    const url=new URL(address);
    return url.origin==='https://kavaleris-rewards.up.railway.app' && !url.username && !url.password;
  }catch{return false;}
}
function taskPanel(task) {

  const panel = el('section', undefined, 'panel');
  const head = el('div', undefined, 'task-header');
  head.append(el('span', task.kind==='bug' ? 'Баг · '+task.number : task.number, 'task-number'), el('span', task.tier, 'tier'));
  panel.append(head, el('h1', task.title), status(task));
  if(task.kind==='delegated'){
    if(task.reason)field(panel,'Причина остановки',task.reason);
    if(task.stage==='review')field(panel,'Приёмка','Для приёмки откройте задачу в режиме Сергея.');
    if(hasStandHelp(task.preview))panel.append(standHelp(task.preview));
    for(const [label,value] of task.fields)field(panel,label,cardCopy(value));
    return panel;
  }
  if (task.shared_task) field(panel,'Автор','Сергей');
  if (task.accepted_by_owner) field(panel,'Приёмка','Принял Александр в роли Сергея.');
  if (task.tier_reason) field(panel,'Сложность',cardCopy(task.tier_reason));
  if (task.base_release) field(panel, 'Релиз при создании', task.base_release);
  if (['review','accepted'].includes(task.stage) && state.actions.length) {
    const actions = el('div', undefined, 'actions');
    state.actions.forEach(entry => actions.append(actionButton(
      entry.label, entry.command, entry.command === 'accept' || entry.command.startsWith('include:') ? 'primary' : 'secondary',
    )));
    panel.append(actions);
    if(hasStandHelp(task.preview))panel.append(standHelp(task.preview));
  } else if (task.stage !== 'accepted') field(panel, 'Следующее действие', task.next);
  if (task.version) field(panel, 'Версия', task.version);
  if (task.feedback.length) field(panel, 'Последнее замечание', cardCopy(task.feedback.at(-1)));
  if (task.problem) field(panel, 'Проблема после релиза', task.problem);
  if(task.kind==='bug')bugDetails(panel,{...task,change:cardCopy(task.change)});
  else {
    field(panel, 'Где меняется', task.path);
    field(panel, 'Что меняется', cardCopy(task.change));
  }
  field(panel, 'Как проверить', cardCopy(task.check));
  if (task.details.length) field(panel, task.feedback.length ? 'На приложенном снимке' : 'Дополнительные детали', cardCopy(task.details.join('\n')));
  if (task.frozen) field(panel,'Сохранить',cardCopy(task.frozen));
  if (state.locked) {
    for (const label of state.locked) {
      const locked=el('button',label,'action secondary locked-action');
      locked.setAttribute('aria-disabled','true');locked.disabled=true;
      panel.append(locked);
    }
  }
  return panel;
}
function inputForm() {
  const wrapper = el('section', undefined, 'input-form');
  const field = el('textarea');
  field.maxLength = 4000;
  field.dataset.key = state.input_key;
  field.setAttribute('aria-label', 'Описание');
  const question = state.phase === 'question';
  field.placeholder = ['feedback','problem'].includes(state.view[0]) ? 'Напишите замечание…'
    : question ? 'Ваш ответ…' : state.bug ? 'Что вы сделали и что пошло не так?' : 'Что нужно изменить?';
  let deviceInput;
  try { deviceInput = localStorage.getItem('tasks-input:' + state.input_key); } catch {}
  field.value = inputCache.get(state.input_key) ?? deviceInput ?? state.input ?? '';
  field.oninput = () => {
    for(const choice of screen.querySelectorAll('[aria-pressed]'))choice.setAttribute('aria-pressed',String(choice.textContent===field.value));
    remember();
    const label = document.querySelector('.saved');
    if (label) label.textContent = field.value.length>field.maxLength ? draftHint(field) : field.value ? 'Сохраняем…' : '';
    clearTimeout(scratchTimer);
    scratchTimer = setTimeout(() => saveScratch().catch(() => {}), 500);
  };
  wrapper.append(field);
  {
    const tools = el('div', undefined, 'input-tools');
    const voice=el('button','Записать голосом','tool');
    voice.dataset.microphone='true';
    voice.onclick=()=>capture ? stopRecording() : startRecording();
    tools.append(voice);
    for(const [label,kind,accept] of [['Скриншот','photo','image/png,image/jpeg,image/webp'],['Аудиофайл','voice','audio/*,.ogg,.m4a,.webm']]){
      const button=el('button',label,'tool');
      const file=el('input'); file.type='file';file.accept=accept;file.hidden=true;
      file.onchange=()=>{if(file.files.length)upload(file.files[0],kind);};
      button.onclick=()=>file.click();
      tools.append(button,file);
    }
    for(const [i,file] of state.files.entries()){
      const remove=el('button','Убрать скриншот '+(i+1),'action secondary');
      remove.onclick=()=>act('remove',{file});wrapper.append(remove);
    }
    wrapper.append(tools);
  }
  const send = el('button', question ? 'Отправить ответ' : 'Отправить', 'action primary');
  send.onclick = () => {
    if(field.value.length>field.maxLength)return tell('Сократите текст до 4000 символов.');
    if (!field.value.trim() && !state.files.length) { field.focus(); return; }
    act('input', {kind:'text', text:field.value});
  };
  const feedback=el('div',draftHint(field),'saved');
  feedback.setAttribute('role','status');
  wrapper.append(send,feedback);

  return wrapper;
}
function taskCount(count,nominative=false) {
  const form=count%100>=11 && count%100<=14 ? 'задач'
    : count%10===1 ? (nominative?'задача':'задачу') : [2,3,4].includes(count%10) ? 'задачи' : 'задач';
  return count+' '+form;
}
function releaseStatusLine(release) {
  const status=release.published || (release.reviewed && !release.approval_pending) ? 'accepted' : 'decision';
  const line=el('span',release.label,'status '+status);
  if(release.base)Object.assign(line.dataset,{releaseBase:release.base,label:release.label,status});
  line.setAttribute('role','status');
  return line;
}
function renderManagement(){
  const panel=el('section',undefined,'settings-panel');
  panel.setAttribute('aria-label','Управление разработкой');
  function setting(title,enabled,on,off,icon,description){
    const row=el('button',undefined,'setting-row');
    row.setAttribute('role','switch');
    row.setAttribute('aria-label',title);
    row.setAttribute('aria-checked',String(enabled));
    if(description)row.setAttribute('aria-description',description);
    const command=enabled?off:on;
    if(state.actions.some(entry=>entry.command===command)){
      row.onclick=()=>act(command);
    }else row.setAttribute('aria-disabled','true');
    const ns='http://www.w3.org/2000/svg';
    const svg=document.createElementNS(ns,'svg');
    svg.setAttribute('viewBox','0 0 24 24');
    svg.setAttribute('aria-hidden','true');
    const path=document.createElementNS(ns,'path');
    path.setAttribute('d',icon);
    svg.append(path);
    row.append(svg,el('span',title),el('span',undefined,'setting-track'));
    panel.append(row);
  }
  const archive=state.auto_archive;
  if(archive){
    setting('Архивация в Linear',archive.enabled,'archive_on','archive_off',
      'M3 4h18v4H3z M5 8v12h14V8 M10 12h4',
      'После выпуска архивировать старые закрытые задачи при превышении лимита. '+(archive.info||''));
    setting('Приём задач',state.admission,'resume_intake','pause_intake',
      'M3 14h5l2 3h4l2-3h5 M3 14l3-9h12l3 9v6H3z M12 7v5 M9.5 9.5h5',
      'Приём новых задач в роли Сергея');
  }
  if(state.operator_view){
    const roles=el('div',undefined,'settings-roles');
    roles.setAttribute('role','group');
    roles.setAttribute('aria-label','Рабочая роль');
    for(const [role,title] of [['owner','Александр'],['sergey','Сергей']]){
      const selected=role===state.operator_view;
      const button=el('button',title);
      button.setAttribute('aria-pressed',String(selected));
      if(!selected)button.onclick=()=>act('view_'+role);
      roles.append(button);
    }
    const group=el('div',undefined,'settings-role-row');
    group.append(roles);
    panel.append(group);
  }
  screen.append(panel);
  for(const entry of state.actions.filter(a=>a.command.startsWith('consent:'))){
    screen.append(actionButton(entry.label,entry.command));
  }
}
function renderReleaseActions(){
  for(const entry of state.actions){
    if(state.release_card?.available?.some(item=>entry.command==='include:'+item.number))continue;
    if(entry.command.startsWith('include:') || ['review_bundle','reconcile','list','launch','approve_release','retry_release','authorize_public','verified_release','report_release',
        'windows_auto','windows_manual','manual_pass','manual_fail','refresh_backup'].includes(entry.command)){
      const button=actionButton(entry.label,entry.command,['report_release','windows_manual','manual_fail','list'].includes(entry.command)?'secondary':'primary');
      if(['launch','approve_release'].includes(entry.command))button.dataset.launch='true';
      screen.append(button);
    }
  }
}
function taskListRow(task,command) {
  const row=el('section',undefined,'task-row task-entry');
  row.setAttribute('aria-label',task.number);
  const title=task.kind==='bug'?'Баг · '+task.number:task.number;
  const header=el('div',undefined,'task-header');
  const label=el('div',title,'task-number');
  const level=task.category || task.release_tier || task.tier;
  if(level && level!=='—')label.append(el('span',level,'tier'));
  const mark=el('span',task.category_pending?'Сохраняем…':task.waiting?'Ожидайте…':task.included?'✓ В составе':'','decision-mark');
  mark.setAttribute('role','status');
  const consent={pending:'На согласовании',approved:'Согласовано',returned:'На доработку',rejected:'Отклонено',missing:'Нужно согласование'};
  if(!mark.textContent && consent[task.consent])mark.textContent=consent[task.consent];
  label.append(mark);
  header.append(label);
  const options=el('div',undefined,'actions');
  options.id='options-'+task.number;
  options.hidden=true;
  const commands=state.actions.filter(e=>e.command==='tier:'+task.number || e.command==='include:'+task.number || e.command==='archive:'+task.number || e.command==='ask:'+task.number || e.command==='consent:'+task.number);
  if(commands.length){
    const toggle=el('button','Действия','bundle-toggle');
    toggle.setAttribute('aria-controls',options.id);
    toggle.setAttribute('aria-expanded','false');
    toggle.onclick=()=>{
      const opening=options.hidden;
      for(const other of screen.querySelectorAll('.bundle-toggle[aria-expanded=true]')){
        other.setAttribute('aria-expanded','false');
        document.getElementById(other.getAttribute('aria-controls')).hidden=true;
      }
      options.hidden=!opening;
      toggle.setAttribute('aria-expanded',String(opening));
    };
    header.append(toggle);
    for(const entry of commands){
      options.append(actionButton(entry.label,entry.command,/^(include|ask|consent):/.test(entry.command)?'primary':'secondary'));
    }
  }
  const link=el('button',undefined,'task-link');
  link.setAttribute('aria-label',title+' '+task.title+' '+task.label);
  link.append(el('strong',task.title),status(task));
  link.onclick=()=>act(command);
  if(!commands.length && task.stage==='review'){
    const open=el('button','Проверить','bundle-toggle review-task');
    open.setAttribute('aria-label','Проверить '+task.number);
    open.onclick=()=>link.click();
    header.append(open);
  }
  row.onclick=event=>{
    if(!event.target.closest('button,.actions'))link.click();
  };
  row.append(header,link,options);
  if(task.operator_created)row.append(el('p','Александр · права Сергея','hint'));
  if(task.shared_task)row.append(el('p','Автор · Сергей','hint'));
  if(task.category_floor && task.category_floor>task.category){
    row.append(el('p','Для выпуска по риску кода применяется '+task.category_floor+'.','hint'));
  }
  if(task.decision_error)row.append(el('p',task.decision_error,'body-copy'));
  return row;
}
function renderHeaderMenu() {
  const options = state.draft_options;
  draftMenu.hidden = !options.length;
  if (draftMenu.hidden) draftMenu.open = false;
  draftMenuContent.replaceChildren();
  for (const entry of options) {
    draftMenuContent.append(actionButton(entry.label, entry.command, 'secondary'));
  }

}
function showState(next) {
  const stay=state && ['list','release'].includes(next.view[0]) &&
    JSON.stringify(state.view)===JSON.stringify(next.view) && next.list_kind===state.list_kind;
  const scrollY=window.scrollY;
  const enteredMenu = state && state.view[0] !== 'root' && next.view[0] === 'root';
  const published = next.release_card?.published && !state?.release_card?.published;
  const finished = next.release_card?.label==='Опубликован' && state?.release_card?.label!=='Опубликован';
  if(next.speech_id && next.input_key && next.speech_id!==state?.speech_id){
    const key='tasks-input:'+next.input_key;
    const applied=key+':speech';
    let seen=false;
    try{seen=localStorage.getItem(applied)===next.speech_id;}catch{}
    if(!seen || state?.dictating){
      // A new transcript supersedes the cached pre-recording value only once.
      inputCache.set(next.input_key,next.input);
      try{
        localStorage.setItem(key,next.input);
        localStorage.setItem(applied,next.speech_id);
      }catch{}
      notice.hidden=true;
    }
  }
  state = next;
  try {
    render();
    showRelease();
    if(stay)window.scrollTo(0,scrollY);
    if (enteredMenu || published || finished) refreshRelease();
  } catch (error) {
    console.warn('Mini App screen rendering failed:', error.name);
    const panel = el('section', undefined, 'panel');
    panel.append(el('p', 'Не удалось отобразить экран. Данные задачи сохранены.'));
    const retry = el('button', 'Открыть экран снова', 'action primary');
    retry.onclick = () => refresh(true);
    panel.append(retry);
    screen.replaceChildren(panel);
  }
}
function render() {
  const name = state.view[0];
  document.querySelector('#app').classList.toggle('at-home',name==='root');
  const selection = document.querySelector('textarea');
  const focus = selection === document.activeElement && selection?.dataset.key === state.input_key;
  const caret = selection?.selectionStart;
  pageTitle.textContent = name === 'draft' && state.phase === 'ready' ? 'Проверьте описание'
    : name === 'draft' && state.phase === 'question' ? 'Уточнение'
    : state.correction ? 'Замечание · '+state.correction
    : name==='draft' && state.bug ? 'Новый баг'
    : name==='created' && state.task.kind==='bug' ? 'Баг зарегистрирован'
    : name==='card' && state.task.kind==='bug' ? 'Баг' : titles[name] || 'Задачи';
  renderHeaderMenu();
  document.querySelector('#app').classList.toggle('at-settings',name==='manage');
  let roleMark=document.querySelector('#live-role');
  if(state.operator_view==='sergey'){
    if(!roleMark){
      roleMark=el('div','Права Сергея · Рабочий бот','role-mark');
      roleMark.id='live-role';
      document.querySelector('header').after(roleMark);
    }
  }else roleMark?.remove();
  back.hidden = !state.back || ['problem','reset_draft'].includes(name);
  back.textContent = name === 'leave_draft' ? 'Продолжить' : 'Назад';
  home.hidden = ['root','leave_draft'].includes(name);
  screen.replaceChildren();
  if (name === 'manage') {
    renderManagement();
  } else if (name === 'root') {
    const root = el('section', undefined, 'home');
    for (const [title, subtitle, symbol, command, variant] of [
      ...(state.approval_title ? [[state.approval_title,'Ожидает вашего согласования','↗','release:current','']] : []),
      ['Создать задачу', 'Расскажите голосом или текстом', '+', 'new', 'primary'],
      ['Завести баг', 'Сообщите, что работает неправильно', '!', 'bug', 'bug'],
      ['Мои задачи', 'Статусы и проверка', '≡', 'list', ''],
      ['Управление релизами', 'Подготовка и история выпусков', '↗', 'bundle', ''],
      ...(state.owner || state.operator_view ? [['Управление разработкой', state.owner ? 'Настройки и роль' : 'Сменить роль', '⚙', 'manage', '']] : []),
    ]) {
      const button = el('button', undefined, 'home-action ' + variant);
      const copy = el('div');
      copy.append(el('strong', title), el('span', subtitle));
      button.setAttribute('aria-label',title);
      button.append(el('div', symbol, 'symbol'), copy);
      button.onclick = () => { draftMenu.open=false; act(command); };
      root.append(button);
    }
    if (!state.owner && !state.admission) root.prepend(el('p',state.text,'panel'));
    screen.append(root);
  } else if (name === 'bundle') {
    if(state.text)screen.append(el('p',state.text,'body-copy'));
    for(const release of state.releases){
      const button=el('button',undefined,'task-row release-row');
      const current=release.key==='current';
      button.append(el('span',current?'В подготовке':release.execution&&!release.published?'Выпуск':'История бота','task-number'),
        el('strong',release.title),releaseStatusLine(release),el('span',taskCount(release.count,true),'release-count'));
      button.onclick=()=>act('release:'+release.key);
      screen.append(button);
    }
    if(!state.text&&!state.releases.length)screen.append(el('p','Пока нет релизов.','muted'));
    renderReleaseActions();
  } else if (name === 'release') {
    const release=state.release_card;
    if(release){
      const panel=el('section',undefined,'panel release-card');
      panel.append(el('h2',release.title),releaseStatusLine(release));
      if(release.owner_release)panel.append(el('p','Уровень выпуска · '+release.risk,'body-copy release-hint'));
      if(release.items.length && (release.available?.length || release.pending==='developing')){
        panel.append(el('p','В составе','eyebrow'));
      }
      for(const item of release.items){
        const line=el('div',undefined,'field');
        line.append(el('span',item.number+(item.tier?' · '+item.tier:''),'task-number'),el('p',item.title));
        panel.append(line);
      }
      if(release.available?.length){
        panel.append(el('p','Можно добавить','eyebrow'));
        for(const item of release.available){
          const entry=state.actions.find(action=>action.command==='include:'+item.number);
          if(!entry)continue;
          const line=el('div',undefined,'field');
          line.append(el('p',item.title),actionButton(entry.label,entry.command));
          panel.append(line);
        }
      }
      if(release.progress && release.pending==='developing')panel.append(el('p','На стенде, пока вне состава','eyebrow'));
      if(release.progress)panel.append(el('p',release.progress,'body-copy release-hint'));
      if(release.retry_at){
        const clock=el('p','','muted release-hint');
        clock.dataset.retryAt=String(release.retry_at);
        panel.append(clock);
        updateRetryClock(clock);
      }
      if(release.completed?.length){
        const history=el('details');
        history.append(el('summary','Выполненные этапы'));
        for(const label of release.completed)history.append(el('p','✓ '+label));
        panel.append(history);
      }
      if(release.remaining && !release.pending && !(release.remaining===1 && release.progress)){
        panel.append(el('p','Осталось принять или отправить в архив '+taskCount(release.remaining)+'.','muted release-hint'));
      }
      screen.append(panel);
      const stand=state.actions.find(entry=>entry.command==='bundle_stand');
      if(stand && state.preview){
        screen.append(actionButton(stand.label,stand.command,release.owner_release?'secondary':'primary'));
        if(hasStandHelp(state.preview))screen.append(standHelp(state.preview));
      }
      if(release.reviewed && !release.owner_release && !release.pending && !state.can_launch){
        const locked=el('button','Выпустить релиз','action secondary locked-action');
        locked.disabled=true;
        locked.setAttribute('aria-disabled','true');
        screen.append(locked,el('p','Запуск недоступен до проверки условий выпуска.','muted release-hint'));
      }
    }
    if(state.text)screen.append(el('p',state.text,'body-copy'));
    renderReleaseActions();
  } else if (name === 'tier' && state.tier_item) {
    const item=state.tier_item;
    const panel=el('section',undefined,'panel');
    panel.append(el('p',item.number+' · Сейчас '+item.tier,'eyebrow'),el('h2',item.title));
    panel.append(el('p','Выберите новую категорию. Если задача уже в составе релиза, её нужно будет включить заново.','muted'));
    if(item.floor)panel.append(el('p','По результатам проверки кода уровень выпуска не ниже '+item.floor+'.','hint'));
    screen.append(panel);
  } else if (name === 'list') {
    if(state.text)screen.append(el('p',state.text,'body-copy'));
    const groups=el('div', undefined, 'task-groups');
    groups.setAttribute('role','group');
    groups.setAttribute('aria-label','Тип заявки');
    for (const [kind,label,command] of [['task','Доработки','show_tasks'],['bug','Баги','show_bugs'],...(state.counts.archive?[['archive','Архив','show_archive']]:[])]) {
      const current=state.list_kind===kind;
      const tab=el('button',undefined,'task-group');
      tab.setAttribute('aria-pressed',String(current));
      tab.append(el('span',label),el('span',String(state.counts[kind]),'group-count'));
      tab.onclick=()=>{if(!current)act(command);};
      groups.append(tab);
    }
    screen.append(groups);
    if(state.counts.delegated!==undefined){
      const tab=actionButton('Задачи Сергея · '+state.counts.delegated,'show_delegated','secondary');
      tab.setAttribute('aria-pressed',String(state.list_kind==='delegated'));
      groups.after(tab);
    }
    if (!state.tasks.length && !state.drafts.length) {
      screen.append(el('p', state.list_kind==='delegated' ? 'Нет текущих задач Сергея.' : state.list_kind==='bug' ? 'Пока нет багов или сохранённых черновиков.' : 'Пока нет доработок или сохранённых черновиков.', 'muted'));
    }
    const actions = el('div');
    for (const entry of state.actions) {
      if (['show_tasks','show_bugs','show_archive','show_delegated'].includes(entry.command) ||
          /^(include|archive|ask|consent|tier):/.test(entry.command)) continue;
      if (entry.command.startsWith('resume_saved:')) {
        const draft = state.drafts.find(draft => draft.id === entry.command.slice(13));
        const button = el('button', undefined, 'task-row draft-row');
        const label=draft.pending?'Заявка сохранена':draft.kind==='bug'?'Черновик бага':'Черновик';
        button.setAttribute('aria-label',label+' '+draft.title);
        button.append(el('span',label,'task-number'),el('strong',draft.title),
                      el('span',draft.pending || 'Продолжить описание',draft.pending?'status decision':'status'));
        button.onclick = () => act(entry.command);
        actions.append(button);
      } else if (/^(task|inspect):/.test(entry.command)) {
        const task = state.tasks.find(task => task.number === entry.command.split(':')[1]);
        actions.append(taskListRow(task,entry.command));
      } else actions.append(actionButton(entry.label, entry.command, 'secondary'));
    }
    screen.append(actions);
  } else if (name === 'card' || (name==='sergey_task' && state.task)) {
    screen.append(taskPanel(state.task));
  } else if (state.creation_issue) {
    const panel=el('section',undefined,'panel');
    panel.append(el('h2','Создание приостановлено'),el('p',state.creation_issue),el('p',state.text,'muted'));
    screen.append(panel);
  } else if (['draft','details'].includes(name) && ['transcribing','analyzing','creating'].includes(state.phase) && name === 'draft') {
    const panel = el('section', undefined, 'panel progress');
    panel.append(el('div', undefined, 'spinner'), el('h2', state.text));
    screen.append(panel);
  } else {
    const panel = el('section', undefined, 'panel');
    if (name === 'draft' && state.phase === 'empty') {
      if(state.bug)panel.append(el('h1','Опишите ошибку'),
        el('p','Где возникла ошибка? Что вы сделали, что произошло и чего вы ожидали?', 'muted'),
        el('p','Можно записать голос, написать текст или приложить скриншот.', 'hint'));
      else panel.append(el('h1', 'Расскажите о задаче'), el('p', 'Что нужно изменить? Можно голосом или текстом.', 'muted'));
    } else if (name === 'draft' && state.phase === 'ready') {
      const description = state.draft_summary;
      panel.append(el('h1', description.title));
      if(state.bug)bugDetails(panel,description);
      else {
        field(panel, 'Где меняется', description.path);
        field(panel, 'Сейчас', description.actual);
        field(panel, 'Что меняется', description.change);
        field(panel, 'Ожидается', description.expected);
      }
      field(panel, 'Сохранить', description.frozen);
      field(panel, 'Как проверить', description.check);
      field(panel, 'Сложность', description.tier);
      if (description.details.length) field(panel, 'Ваши детали', description.details.join('\n'));
    } else if (name === 'draft' && state.phase === 'question') {
      const turn = state.clarification;
      panel.append(el('h2', 'Нужно уточнение'), el('p', turn.question, 'muted'));
      if (turn.answer) field(panel, 'Ваш ответ', turn.answer);
      for(const choice of turn.choices){
        const option=el('button',choice,'action secondary');
        option.onclick=()=>{
          const input=document.querySelector('textarea');
          input.value=choice; input.dispatchEvent(new Event('input'));
          panel.querySelectorAll('button').forEach(b=>b.setAttribute('aria-pressed',String(b===option)));
        };
        panel.append(option);
      }
    } else if (name === 'created') {
      panel.append(el('p', state.task.number, 'eyebrow'), el('h1', state.task.kind==='bug' ? 'Баг зарегистрирован' : 'Задача создана'),
                   el('p', state.task.title), status(state.task));
      if(['blocked','needs_owner'].includes(state.task.stage) && state.task.next)
        field(panel,'Причина остановки',state.task.next);
    } else panel.append(el('div', state.text, 'body-copy'));
    if(state.transcript && state.phase!=='ready')field(panel,'Расшифровка',state.transcript);
    screen.append(panel);
  }
  const canInput = ['details','feedback','problem'].includes(name) ||
    (name === 'draft' && ['empty','question'].includes(state.phase));
  if (canInput) screen.append(inputForm());
  if (!['root','list','bundle','release','manage'].includes(name) && !(name === 'card' && ['review','accepted'].includes(state.task.stage)) && state.actions.length) {
    const actions = el('div', undefined, 'actions');
    state.actions.forEach((entry,index) => actions.append(actionButton(entry.label,entry.command,
      name==='tier' || index>0 && ['consent','launch'].includes(name) || ['cancel_launch','archive_cancel','details','cancel','cancel_reset','resume_draft','discard_draft','restart','changes','problem','stand'].includes(entry.command) ? 'secondary' : 'primary')));
    screen.append(actions);
  }
  if (focus && canInput) {
    const field = document.querySelector('textarea');
    field.focus({preventScroll:true});
    field.setSelectionRange(caret,caret);
  }
  lockControls();
}
function updateRetryClock(clock){
  if(!clock)return;
  const seconds=Math.ceil(Number(clock.dataset.retryAt)-Date.now()/1000);
  const text=seconds>0 ? 'Следующая сверка через '+seconds+' с.' : 'Ожидаем обновления статуса…';
  if(clock.textContent!==text)clock.textContent=text;
}
async function refresh(force = false) {
  if (authorizationFailed || capture || ((pendingPoll || busy) && !force)) return;
  const sequence=++poll;
  pendingPoll=true;
  const previous=state;
  try {
    const next = await request('/api/state');
    if (sequence!==poll || previous!==state || capture || (busy && !force)) return;
    syncStatus.hidden=true;
    // Mirror tickets rotate independently of the task revision. Keep the
    // action version stable so refreshing a link cannot invalidate acceptance.
    const newLink = rehearsal && state &&
      (next.task?.preview !== state.task?.preview || next.preview !== state.preview);
    if (!state || next.version !== state.version || force || newLink) { remember(); showState(next); }
  } catch (error) {
    if(sequence!==poll || previous!==state || (busy && !force))return;
    if ([401,403].includes(error.status)) authorizationFailed = true;
    if (!state) {
      screen.replaceChildren(el('section', error.message || 'Сервер недоступен. Откройте меню снова.', 'panel'));
    } else {
      syncStatus.textContent=authorizationFailed
        ? 'Сеанс завершён. Откройте «Меню» в Telegram заново.'
        : 'Показаны последние полученные данные. Восстанавливаем связь…';
      syncStatus.hidden=false;
    }
  } finally {
    if(sequence===poll)pendingPoll=false;
  }
}
if(rehearsal){
  const panel=el('aside',undefined,'mirror-bar');
  panel.append(el('strong','ТЕСТ'));
  for(const [role,title] of [['sergey','Сергей'],['owner','Александр']]){
    const button=el('button',title);
    button.setAttribute('aria-pressed',String(actor===role));
    button.onclick=async()=>{
      if(role===actor || busy || capture || state?.dictating)return;
      clearTimeout(scratchTimer);
      try{
        remember();
        await saveScratch();
        sessionStorage.setItem('mirror-role',role);
        location.reload();
      }catch{ tell('Не удалось сохранить черновик. Повторите переключение.'); }
    };
    panel.append(button);
  }
  panel.append(el('span',document.documentElement.dataset.mirror));
  document.querySelector('#app').prepend(panel);
}
back.onclick = () => act('back');
home.onclick = () => act('home');
if (tg?.isVersionAtLeast('6.1')) tg.BackButton.onClick(() => act('back'));
document.addEventListener('visibilitychange', () => {
  if (document.hidden && capture?.step==='recording') stopRecording(true);
  if (!document.hidden) {
    refresh();
    refreshRelease();
  }
});
window.addEventListener('pagehide', () => stopRecording(true));
refresh();
refreshRelease();
setInterval(()=>{
  if(!syncStatus.hidden || document.hidden)return;
  updateRetryClock(screen.querySelector('[data-retry-at]'));
},1000);
setInterval(refresh, 1000);
