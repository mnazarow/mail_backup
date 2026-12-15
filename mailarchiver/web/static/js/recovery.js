/* Восстановление версий выполняется только после серверного расчёта с подписанным отбором. */
"use strict";

async function viewRecovery(c, tab='health', initialId=0) {
  const state=await api('/recovery/health');
  const {accounts,history}=state;
  const field=(label,id,control)=>`<div class="form-row"><label for="rc-${id}">${label}</label>${control}</div>`;
  const boxOptions=accounts.map(a=>`<option translate="no" value="${Number(a.id)}">${esc(a.name)} · ${esc(a.username)}</option>`).join('');
  const dates=v=>v?fmtDate(v):'—';
  const btn=(id,label,cls='')=>`<button class="btn ${cls}" id="rc-${id}">${label}</button>`;
  const kpi=(label,val,sub)=>`<div class="kpi"><div class="k-label">${label}</div><div class="k-value">${val}</div><div class="k-sub">${sub}</div></div>`;
  const table=(cols,rows)=>`<div class="table-wrap"><table class="tbl"><thead><tr>${cols.map(s=>`<th>${s}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`;
  const box=id=>$('#rc-'+id,c);
  const bind=(id,fn)=>{const el=box(id);if(!el)return;el.onclick=async()=>{
    if(el.disabled)return;
    el.disabled=true;
    try{await fn();}catch(e){toastErr(e);}finally{el.disabled=false;}
  };};
  const refresh=(mode,aid)=>viewRecovery(c,mode,aid).catch(toastErr);
  c.innerHTML=`<div class="rc-panel">
    <div class="btn-row">${btn('home','Здоровье архива',tab==='health'?'primary':'')}${btn('assurance','Гарантия восстановления',tab==='assurance'?'primary':'')}${btn('versions','Восстановление на дату',tab==='versions'?'primary':'')}${btn('sources','Другие источники',tab==='sources'?'primary':'')}${btn('refresh','Обновить','ghost')}</div>
    <div id="rc-page" class="rc-panel"></div></div>`;
  const current=()=>Number(box('account')?.value||initialId||0);
  bind('home',()=>refresh('health',current()));
  bind('assurance',()=>refresh('assurance',current()));
  bind('versions',()=>refresh('versions',current()));
  bind('sources',()=>refresh('sources',current()));
  bind('refresh',()=>refresh(tab,current()));
  const page=box('page');
  if(tab==='health'){
    const ratio=state.enabled?Math.round(state.in_time*100/state.enabled)+'%':'—';
    const drill=state.last_drill;
    page.innerHTML=`<div class="rc-figures">
      ${kpi('Полная копия в срок',ratio,`${fmtNum(state.in_time)} / ${fmtNum(state.enabled)} · RPO ${fmtNum(state.rpo_hours)} ч`)}
      ${kpi('Писем в архиве',fmtNum(state.messages),fmtBytes(state.bytes))}
      ${kpi('Свободное место',fmtBytes(state.disk.free),`${fmtBytes(state.daily_input)} / день`)}
      ${kpi('Проверка восстановления',drill.status?esc(t(STATUS_LBL[drill.status]||drill.status)):'—',dates(drill.at))}</div>
    <div class="card"><h3>Состояние архива</h3>
    <div class="rc-status"><div>${state.encryption.blocked?'<b class="badge failed">Запись заблокирована</b>':state.encryption.active?'<span class="badge success">Шифрование включено</span>':'<span class="badge queued">Шифрование писем выключено</span>'}</div>
      <div>Незавершённые операции очистки · ${fmtNum(state.pending_cleanup)}</div>
      <div>Внешняя копия · ${dates(state.replica.last_ok)}</div></div>
    <div class="btn-row">${btn('drill','Проверить восстановление')}${state.replica.enabled?btn('deletions','Предпросмотр удалений'):''}<a href="#/jobs" class="btn ghost">Очередь и задания</a></div>
    <div id="rc-deletion-plan"></div></div>
    <div class="card"><h3>Почтовые ящики</h3>
    ${accounts.length?table(['Ящик','Писем','Последняя полная копия','Статус','Целостность','Пробный возврат последней версии',''],accounts.map(a=>`<tr>
      <td>${uesc(a.name)}<div class="small muted">${uesc(a.username)}</div></td><td>${fmtNum(a.messages)}</td><td>${dates(a.complete_at)}</td>
      <td>${!a.enabled?'<span class="badge queued">Выключен</span>':a.in_time?'<span class="badge success">В срок</span>':'<span class="badge partial">Проверить</span>'}</td>
      <td>${a.integrity_ok?'<span class="badge success">Подтверждена</span>':a.cleanup_blocked?'<span class="badge failed">Есть расхождения</span>':'<span class="badge queued">Нет свежей сверки</span>'}
      <div class="small muted">${dates(a.checked_at)}</div></td><td>${dates(a.trial_at)}</td>
      <td>${a.cleanup_blocked?`<button class="btn danger sm" data-block="${Number(a.id)}">Очистка заблокирована</button>`:''}
      <button class="btn sm" data-versions="${Number(a.id)}">Версии</button></td></tr>`)):'<a href="#/accounts">Добавить ящик</a>'}</div>
    <div class="card"><h3>Прогноз места на диске</h3>
      <div class="btn-row">${btn('savings','Оценить объём дублей')}</div>
      <p id="rc-saved" role="status"></p>
      <p class="muted small">${state.daily_disk===null?'Оценка по объёму поступивших писем за 28 дней без учёта сжатия, удаления и роста базы.':
        t('Остаток по наблюдаемому расходу места на всём томе')+' · '+fmtBytes(state.daily_disk)+' / '+t('день')}</p>
      ${state.daily_input||state.daily_disk!==null?table(['Дней','Поступит','Остаток'],state.forecast.map(f=>`<tr><td>${f.days}</td><td>${fmtBytes(f.input_bytes)}</td><td>${f.free_after>=0?fmtBytes(f.free_after):'−'+fmtBytes(-f.free_after)}</td></tr>`)):'<div class="muted">Недостаточно данных для прогноза</div>'}
    </div>`;
    $$('[data-block]',c).forEach(el=>el.onclick=()=>refresh('assurance',Number(el.dataset.block)));
    $$('[data-versions]',c).forEach(el=>el.onclick=()=>refresh('versions',Number(el.dataset.versions)));
    bind('drill',async()=>{await api('/drill/run',{method:'POST'});toast('Задание поставлено в очередь');});
    bind('savings',async()=>{
      const d=await api('/recovery/savings');
      box('saved').textContent=t('Совпадающие письма до сжатия')+' · '+fmtNum(d.total-d.unique_count)+' / '+fmtNum(d.total)+' · '+fmtBytes(d.saved);
    });
    bind('deletions',async()=>{
      const data=await api('/recovery/deletions');
      box('deletion-plan').innerHTML=`<h3>Предпросмотр удалений</h3>
        <p>К удалению · ${fmtNum(data.total)}　Защищено · ${fmtNum(data.protected)}</p>
        ${data.blocked?'<b class="badge failed">Удаление заблокировано</b>':''}
        ${table(['Ящик','К удалению','Защищено','Порог'],data.accounts.map(a=>`<tr><td>№${Number(a.account_id)}</td><td>${a.total}</td><td>${a.protected}</td><td>${a.limit}</td></tr>`))}
        ${table(['Путь','Защищено'],data.items.map(i=>`<tr><td>${uesc(i.path)}</td><td>${i.protected?'✓':'—'}</td></tr>`))}
        ${data.truncated?'<p class="muted">Показана часть списка</p>':''}`;
    });
    return;
  }
  if(!accounts.length){ page.innerHTML='<div class="card"><a href="#/accounts">Добавить ящик</a></div>';return; }
  const accountField=field('Почтовый ящик','account',`<select id="rc-account">${boxOptions}</select>`);
  const job=async (action,body,aid=current())=>{
    const j=await api('/recovery/'+aid+'/'+action,{method:'POST',body});
    const result=box('result');
    if(result)result.innerHTML=`<a href="#/jobs">Задание №${Number(j.job_id)} · Очередь и задания</a>`;
    toast('Задание поставлено в очередь','#'+j.job_id);
  };
  if(tab==='assurance'){
    page.innerHTML=`<div class="card">${accountField}
      <p>Сверка проверяет UID и все файлы ящика, включая письма, оставшиеся только в архиве. Глубокая сверка повторно скачивает доступные оригиналы для сравнения SHA-256.</p>
      <div class="btn-row">${btn('check','Сверить с архивом','primary')}${btn('strong','Глубокая сверка')}${btn('trials','Перейти к версиям')}</div>
      <p id="rc-result" role="status"></p></div><div class="rc-panel" id="rc-log"></div>`;
    if(initialId)box('account').value=String(initialId);
    box('account').onchange=()=>refresh('assurance',current());
    bind('check',()=>job('run',{operation:'assurance'}));
    bind('strong',async()=>{
      if(await confirmDlg('Глубокая сверка','Потребуется повторное чтение писем с сервера. Продолжить?'))
        await job('run',{operation:'assurance',strong:true});
    });
    bind('trials',()=>refresh('versions',current()));
    const aid=current(), log=box('log'), selected=accounts.find(a=>a.id===aid);
    const rows=Object.values(selected?.versions||{}).filter(v=>v.point);
    const details=r=>{
      if(r.kind==='trial')return `<h4>Пробное восстановление · ${dates(r.at)}</h4><p>${uesc(r.point)} · ${fmtNum(r.verified)} · ${fmtBytes(r.bytes)} · ${Number(r.seconds)} с</p>`;
      if(r.kind==='release')return `<h4>Блокировка снята · ${dates(r.at)}</h4>${uesc(r.actor)} · №${Number(r.check)}`;
      const f=r.totals, local=r.local_files;
      const title=`<h4>№${Number(r.id)} · ${dates(r.checked_at)} · ${r.verify_server?'Глубокая сверка':'Сверка'}</h4>`;
      if(r.error)return title+'<b class="badge failed">Сверка не завершена</b> '+uesc(r.error);
      return title+`<div class="btn-row">${!r.fresh?'<b class="badge partial">Сверка устарела</b>':''}
        ${r.complete?'<span class="badge">Сверка завершена</span>':'<b class="badge failed">Есть расхождения</b>'}
        ${r.blocked?'<b class="badge failed">Блокировка при сверке</b>':''}
        ${r.can_release?`<button class="btn danger sm" data-release="${Number(r.id)}">Принять опись и снять блокировку</button>`:''}</div>
        ${r.cumulative?`<p class="badge failed">${t('Накопленная потеря')} · ${uesc(r.cumulative.folder)} · ${fmtNum(r.cumulative.removed)} / ${fmtNum(r.cumulative.before)} · ${dates(r.cumulative.since)}</p>`:''}
        ${r.needs_strong?'<p>Нужна повторная глубокая сверка</p>':''}
        ${local?`<p>Локальных файлов · ${fmtNum(local.count)} / ${fmtBytes(local.bytes)}　Повреждено · ${fmtNum(local.corrupt)}</p>
          ${local.samples.map(v=>`<p>${uesc(v.folder)} · UID ${Number(v.uid)} · №${Number(v.id)}</p>`).join('')}`:''}
        <p>На сервере · ${fmtNum(f.server)}　Совпало по UID · ${fmtNum(f.indexed)} / ${fmtBytes(f.indexed_bytes)}　Снято с хранения · ${fmtNum(f.retired)}</p>
        <p>Исчезло с сервера · ${fmtNum(f.removed)}　Нет в архиве · ${fmtNum(f.missing)}　Расхождения SHA-256 · ${r.verify_server?fmtNum(f.different):'—'}</p>
        <details><summary>Папки · ${fmtNum(r.folders.length)}　Недоступно · ${fmtNum(r.unreadable.length)}</summary>
        ${table(['Папка','На сервере','Совпало по UID','Отсутствует','Отличается','Исчезло','Добавлено'],r.folders.map(v=>`<tr>
          <td>${uesc(v.folder)} ${v.reset?'UIDVALIDITY ⚠':''}${v.absent?'⚠':''}</td>
          ${['server','indexed','missing','different','removed','added'].map(k=>`<td>${k==='different'&&!r.verify_server?'—':fmtNum(v[k])}${v[k+'_sample']?`<div class="small muted">UID ${v[k+'_sample'].map(Number).join(', ')}</div>`:''}</td>`).join('')}</tr>`))}
        ${r.unreadable.map(v=>`<p>${uesc(v.folder)} · ${uesc(v.error)}</p>`).join('')}
        <p>Исключённые папки · ${r.excluded.map(v=>uesc(v)).join(', ')||'—'}</p></details>`;
    };
    const load=async before=>{
      const data=await api('/recovery/'+aid+'/checks'+(before?'?before='+Number(before):''));
      if(!log.isConnected)return;
      log.innerHTML=`<div class="card">${data.blocked?'<b class="badge failed">Очистка заблокирована</b>':''}
        ${rows.map(v=>`<p>${uesc(v.point)} · ${v.trial?t('Пробное восстановление')+' '+dates(v.trial.at):t('Восстановление не проверялось')}</p>`).join('')||'<p>Нет подтверждённых версий</p>'}
        ${!before&&!data.items.some(r=>r.kind==='check')?'<p>Нет недавней сверки</p>':''}</div>
        ${data.items.map(r=>`<div class="card">${details(r)}</div>`).join('')}
        ${data.next?btn('more','Более ранние проверки'):''}`;
      bind('more',()=>load(data.next));
      ctlBind(log,'[data-release]',async el=>{
        if(!await confirmDlg('Снять блокировку','Новая опись станет исходной. Снова будут разрешены операции очистки.'))return;
        await api('/recovery/'+aid+'/release',{method:'POST',body:{check:Number(el.dataset.release),confirm:true}});
        await load(null);
      });
    };
    await load(null);
    return;
  }
  if(tab==='sources'){
    page.innerHTML=`<div class="card"><h3>Копирование через API</h3><p>Версии почты, календарей, контактов и правил сохраняются отдельно. Они не разрешают очистку оригиналов.</p>
      <div class="rc-fields">${accountField}${field('Источник','provider',`<select id="rc-provider">${state.providers.map(p=>`<option value="${esc(p)}">${esc(({graph:'Microsoft Graph',gmail:'Gmail',ews:'Exchange EWS',caldav:'CalDAV',carddav:'CardDAV',sieve:'Sieve',acl:'IMAP ACL'})[p])}</option>`).join('')}</select>`)}</div>
      <div class="form-row check"><input type="checkbox" id="rc-full"><label for="rc-full">Полное копирование</label></div>
      ${btn('native','Создать копию','primary')}<p id="rc-result" role="status"></p></div>`;
    if(initialId)box('account').value=String(initialId);
    bind('native',()=>job('run',{operation:'native',provider:box('provider').value,full:box('full').checked}));
    return;
  }
  if(!history.length){
    page.innerHTML='<div class="card"><h3>Хранилище версий не настроено</h3><p>Укажите существующие каталоги вне рабочих данных в config.yaml и перезапустите службу.</p><pre translate="no">history:\n  roots: ["/mnt/history-a", "/mnt/history-b"]\n  cron: "0 3 * * *"</pre></div>';
    return;
  }
  page.innerHTML=`<div class="card"><div class="rc-fields">${accountField}
    ${field('Хранилище','store',`<select id="rc-store">${history.map(x=>`<option translate="no" value="${esc(x.id)}">${x.available?'':'⚠ ' }${esc(x.path)}</option>`).join('')}</select>`)}
    </div><div class="btn-row">${btn('capture','Создать версию','primary')}${history.length>1?btn('all','Во все хранилища'):''}</div>
    <p class="small muted" id="rc-evidence"></p><div id="rc-damaged" role="alert"></div><div id="rc-result" role="status"></div></div>
    <div class="card" id="rc-options"></div><div id="rc-list"></div>`;
  if(initialId)box('account').value=String(initialId);
  const store=()=>box('store').value;
  const path=()=>'/recovery/'+current()+'/';
  const query=(name,params)=>api(path()+name+'?'+new URLSearchParams({store:store(),...params}));
  const point=()=>box('point').value;
  let version=0, request=0;
  const load=async()=>{
    const seq=++version;
    request++;
    box('options').innerHTML='<div class="spinner"></div>';
    box('list').innerHTML='';
    const item=accounts.find(a=>a.id===current()).versions[store()];
    box('evidence').textContent='';
    box('damaged').textContent='';
    const {items,damaged=[]}=await query('points',{});
    if(seq!==version)return;
    if(damaged.length)box('damaged').textContent='⚠ '+t('Подпись не подтверждена. Выберите исправную версию вручную.')+' '+damaged.slice(0,10).join(', ');
    if(!items.length){
      box('options').textContent=damaged.length?t('Нет версий с подтверждённой подписью.'):t('Нет версий. Создайте первую копию.');
      return;
    }
    const showEvidence=()=>{
      const chosen=items.find(v=>v.point===point());
      if(!chosen){box('evidence').textContent='';return;}
      const trial=chosen.current_source?chosen.trial:null;
      const offsite=chosen.current_source&&item.cold?.point===chosen.point?item.cold:null;
      box('evidence').textContent=t('Пробное восстановление')+' · '+
        (trial?dates(trial.at)+' · '+trial.verified+' / '+trial.seconds+' s · RTO '+state.rto_minutes+' min '+(trial.seconds<=state.rto_minutes*60?'✓':'⚠'):t('Нет подтверждения для выбранной версии'))+
        '   /   '+t('Внешняя копия версий')+' · '+(offsite?t('Выгружено')+' · '+dates(offsite.transferred_at):t('Нет подтверждения для выбранной версии'));
    };
    const opts=items.map(v=>`<option value="${esc(v.point)}">${dates(v.created_at)} · ${fmtNum(v.messages)} · ${fmtBytes(v.bytes)}${v.current_source?'':' · '+t('Прежний источник')}</option>`).join('');
    box('options').innerHTML=`<h3>Точка восстановления</h3>
      <div class="rc-fields">${field('На конец дня UTC','day','<input id="rc-day" type="date">')}
      ${field('Версия','point',`<select id="rc-point">${opts}</select>`)}
      ${field('Сравнить с','other',`<select id="rc-other"><option value="">Текущий архив</option>${opts}</select>`)}</div>
      <div class="btn-row">${btn('browse','Показать письма')}${btn('compare','Сравнить')}${btn('verify','Проверить файлы')}${btn('trial','Пробное восстановление')}${btn('heal','Исправить повреждения','danger')}</div>
      <hr><h3>Восстановить в локальный архив</h3><div class="rc-fields">
      ${field('Получатель','target',`<select id="rc-target">${boxOptions}</select>`)}
      ${field('Исходная папка','folder','<input id="rc-folder" placeholder="Все папки">')}
      ${field('Префикс папки','prefix','<input id="rc-prefix" maxlength="255" placeholder="В исходные папки">')}</div>
      ${btn('plan','Рассчитать восстановление','primary')}`;
    box('target').value=String(current());
    const resetList=()=>{request++;box('list').innerHTML='';};
    const toggleActions=()=>{
      ['verify','trial','heal','browse','compare','plan'].forEach(k=>box(k).disabled=!point());
      showEvidence();
    };
    if(damaged.length){
      box('point').insertBefore(new Option(t('Выберите версию'),''),box('point').firstChild);
      box('point').value='';
      box('day').disabled=true;
    }
    toggleActions();
    box('day').onchange=()=>{
      const d=box('day').value;
      const v=items.find(x=>!d||x.created_at.slice(0,10)<=d);
      resetList();box('point').value=v?v.point:'';
      toggleActions();
      if(!v)toast('Нет версии на эту дату','','warn');
    };
    box('point').onchange=()=>{box('day').value='';resetList();toggleActions();};
    box('folder').oninput=box('other').onchange=resetList;
    box('target').onchange=box('prefix').oninput=()=>{request++;};
    const plan=async mid=>{
      const aid=current(), source=point(), dest=Number(box('target').value), id=++request;
      const body={point:source,store:store(),folder:mid?null:(box('folder').value||null),prefix:box('prefix').value,mid,target_id:dest};
      const p=await api(path()+'preview',{method:'POST',body});
      if(seq!==version||id!==request)return;
      const who=accounts.find(a=>a.id===dest);
      const selected=items.find(x=>x.point===source);
      const origin=accounts.find(a=>a.id===aid);
      const details=`<p>${uesc(origin.name)} · ${dates(selected.created_at)}</p><p>→ ${uesc(who.name)} · ${uesc(who.username)}</p><p>${uesc(body.prefix||'/')}</p><p>Будет добавлено · ${p.planned}</p><p>Уже есть · ${p.skipped}</p><p>Конфликты · ${p.conflicts}</p><p>Существующие письма сохранятся.</p>`;
      if(!p.planned){modal('Расчёт восстановления',details);return;}
      if(await confirmDlg('Подтвердите восстановление',details,{okText:'Восстановить',html:true,okClass:'primary'}))
        if(seq===version&&id===request)await job('restore',{selection:p.selection,token:p.token},aid);
    };
    bind('plan',()=>plan(null));
    for(const operation of ['verify','trial','heal']){
      bind(operation,async()=>{
        const body={operation,store:store(),point:point(),confirm:operation==='heal'};
        if(operation==='heal'&&!await confirmDlg('Исправить повреждения','Будут заменены повреждённые файлы с подтверждённой контрольной суммой.'))return;
        await job('run',body);
      });
    }
    const browse=async(compare,offset=0)=>{
      const id=++request;
      const data=compare?await query('compare',{point:point(),other:box('other').value}):await query('browse',{point:point(),offset,folder:box('folder').value});
      if(id!==request||seq!==version)return;
      const header=compare?`<p>Добавлено · ${data.added}　Убрано · ${data.removed}　Изменено · ${data.changed}　Без изменений · ${data.unchanged}</p>`:`<p>Всего писем · ${data.total}</p>`;
      const rows=data.items.map(i=>`<tr><td>${uesc(i.folder)}</td><td>${uesc(i.subject,'(без темы)')}<div class="small muted">${uesc(i.from_addr)}</div></td><td>${dates(i.internaldate)}</td><td>${fmtBytes(i.size)}</td>
        <td>${compare?esc(t(({added:'Добавлено',removed:'Убрано',changed:'Изменено'})[i.change])):`<button class="btn sm" data-mid="${Number(i.mid)}">Восстановить</button>`}</td></tr>`);
      box('list').innerHTML=`<div class="card">${header}${table(['Папка','Тема','Дата','Размер',''],rows)}
        <div class="btn-row">${offset?btn('prev','Назад'):''}${data.total>offset+100?btn('next','Далее'):''}${data.truncated?'<p>Показана часть списка</p>':''}</div></div>`;
      bind('prev',()=>browse(false,offset-100));bind('next',()=>browse(false,offset+100));
      $$('[data-mid]',box('list')).forEach(el=>el.onclick=()=>plan(Number(el.dataset.mid)).catch(toastErr));
    };
    bind('browse',()=>browse(false));bind('compare',()=>browse(true));
  };
  bind('capture',()=>job('run',{operation:'capture',store:store()}));
  bind('all',()=>job('run',{operation:'capture'}));
  const reload=()=>load().catch(e=>{box('options').textContent=e.message;});
  box('account').onchange=box('store').onchange=reload;
  await reload();
}
