/* Временные права и поиск по архиву. Ограничение области проверяет сервер. */
"use strict";

const grantNames = {manager:'Руководитель отдела',analyst:'Аналитик ящика',case:'Чтение дела',
  mailbox:'Чтение ящика',auditor:'Журнал действий',recovery:'Восстановление в отдельную папку'};
function ctlOptions(rows) {
  return rows.map(a=>`<option translate="no" value="${esc(a.id)}">${esc(a.name??a.username)}</option>`).join('');
}
function ctlBind(root,sel,action) {
  $$(sel,root).forEach(b=>b.onclick=async()=>{
    if(b.disabled)return;
    b.disabled=true;
    try{await action(b);}catch(e){toastErr(e);}finally{b.disabled=false;}
  });
}
function ctlTable(cols,rows) {
  return rows.length?`<div class="table-wrap"><table class="tbl"><thead><tr>${cols.map(s=>`<th>${s}</th>`).join('')}</tr></thead>
    <tbody>${rows.map(row=>`<tr>${row.map(cell=>`<td>${cell}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`:'<p class="muted">Нет данных</p>';
}
async function viewControl(c) {
  const limited=roleCode()==='l';
  const d=await api(limited?'/limited':'/control');
  const expires=v=>fmtDate(Number(v)*1000);
  const names=['Разрешение','Область','Действует до',''];
  const scopeLabel=g=>{
    if(limited||!g.scope||g.kind==='manager')return uesc(g.scope,'—');
    const target=(g.kind==='case'?d.cases:d.accounts).find(a=>a.id===Number(g.scope));
    return target?uesc(target.name)+' · №'+Number(target.id):uesc(g.scope);
  };
  const rows=d.grants.map(g=>[...(limited?[]:[uesc(g.username)]),esc(grantNames[g.kind]),scopeLabel(g),expires(g.expires),
    `<button class="btn sm" data-gid="${Number(g.id)}">${limited?'Открыть':'Отозвать'}</button>`]);
  const grants=`<div class="card"><div class="btn-row"><h3>Временный доступ</h3><button class="btn ghost" id="ctl-refresh">Обновить</button></div>
    ${ctlTable(limited?names:['Пользователь',...names],rows)}</div>`;
  c.innerHTML='<div class="rc-panel"></div>';
  const panel=c.firstElementChild;
  const refresh=async()=>{
    if(!panel.isConnected)return;
    panel.inert=true;
    try{await viewControl(c);}finally{panel.inert=false;}
  };
  if(limited){
    panel.innerHTML=grants+'<div id="ctl-detail"></div>';
    ctlBind(panel,'[data-gid]',b=>viewLimited($('#ctl-detail',panel),Number(b.dataset.gid),0));
  }else{
    panel.innerHTML=`<div class="card"><h3>Назначить доступ</h3>${d.users.length?`<form id="ctl-form"><div class="rc-fields">
      <div class="form-row"><label for="ctl-person">Пользователь</label><select id="ctl-person" required>${ctlOptions(d.users)}</select></div>
      <div class="form-row"><label for="ctl-kind">Разрешение</label><select id="ctl-kind">${Object.entries(grantNames).map(([k,v])=>`<option value="${k}">${v}</option>`).join('')}</select></div>
      <div class="form-row"><label for="ctl-scope">Область</label><select id="ctl-scope" required></select></div>
      <div class="form-row"><label for="ctl-hours">Срок в часах</label><input id="ctl-hours" type="number" min="1" max="2160" required value="24"></div></div>
      <button class="btn primary">Выдать разрешение</button></form>`:
      '<a href="#/users">Создайте пользователя с ограниченным доступом</a>'}</div>${grants}
      <div class="card"><h3>Согласование операций</h3>
      <p>${d.dual?'Требуется второй администратор':'Согласование выключено'} · Лимит скачиваний в минуту · ${Number(d.limit)||'∞'}</p>
      ${ctlTable(['Инициатор','Заявка','Действует до',''],d.approvals.map(a=>[uesc(a.username),
        `<code>${esc(a.digest.slice(0,12))}</code><br>${uesc(a.label)}`,expires(a.expires),
        a.approver?'Согласовано':a.username===State.user.username?'Ожидает решения':
          `<div class="btn-row"><button class="btn sm" data-allow="1" data-key="${esc(a.digest)}">Согласовать</button>
            <button class="btn sm danger" data-allow="0" data-key="${esc(a.digest)}">Отклонить</button></div>`]))}</div>`;
    const form=$('#ctl-form',panel);
    if(form){
      const kind=$('#ctl-kind',form), scope=$('#ctl-scope',form);
      kind.value=d.accounts.length?'analyst':d.departments.length?'manager':d.cases.length?'case':'auditor';
      kind.onchange=()=>{
        scope.disabled=kind.value==='auditor';
        scope.closest('.form-row').hidden=scope.disabled;
        scope.innerHTML=scope.disabled?'<option value="">—</option>':ctlOptions(kind.value==='manager'?
          d.departments.map(name=>({id:name,name})):kind.value==='case'?d.cases:d.accounts);
        if(!scope.options.length)scope.innerHTML='<option value="">Нет данных</option>';
      };
      kind.onchange();
      form.onsubmit=async e=>{
        e.preventDefault();
        const button=$('button',form);
        if(button.disabled)return;
        button.disabled=true;
        try{
          await api('/control/grants',{method:'POST',body:{user_id:Number($('#ctl-person',form).value),kind:kind.value,
            scope:scope.value,hours:Number($('#ctl-hours',form).value)}});
          await refresh();
        }catch(err){toastErr(err);}finally{button.disabled=false;}
      };
    }
    ctlBind(panel,'[data-gid]',async b=>{
      await api('/control/grants/'+b.dataset.gid,{method:'DELETE'});await refresh();
    });
    ctlBind(panel,'[data-key]',async b=>{
      const allow=b.dataset.allow==='1';
      if(!await confirmDlg(allow?'Согласовать':'Отклонить',b.closest('tr').innerText))return;
      await api('/control/decision',{method:'POST',body:{digest:b.dataset.key,allow}});await refresh();
    });
  }
  ctlBind(panel,'#ctl-refresh',refresh);
}

async function viewLimited(parent,gid,offset) {
  const route='/limited/'+gid;
  parent.innerHTML='<div class="card"></div>';
  const page=parent.firstElementChild;
  const d=await api(route+'?offset='+offset);
  if(!page.isConnected)return;
  if(d.audit){
    page.innerHTML=ctlTable(['Дата','Пользователь','Действие'],d.audit.map(r=>[fmtDate(r.ts),uesc(r.user),uesc(r.action)]));
  }else if(d.totals){
    page.innerHTML='<h3>За последние 30 дней</h3>'+ctlTable(['Ящик','Ожидают','Просрочено','SLA','FCR',''],
      d.totals.map(({name,values:v,complete})=>[uesc(name),fmtNum(v.unanswered),fmtNum(v.overdue),
        v.sla_pct==null?'—':esc(v.sla_pct)+'%',v.fcr_pct==null?'—':esc(v.fcr_pct)+'%',complete?'':'Неполные данные']));
  }else if(d.versions){
    page.innerHTML=ctlTable(['Дата','Писем','Версия',''],d.versions.map((v,i)=>[fmtDate(v.created_at),fmtNum(v.messages),uesc(v.point),
      `<div class="btn-row"><button class="btn sm" data-version="${i}" data-op="trial">Проверить</button>
       <button class="btn sm" data-version="${i}" data-op="preview">Предпросмотр</button></div>`]));
    ctlBind(page,'[data-version]',async b=>{
      const {store,point}=d.versions[Number(b.dataset.version)];
      const r=await api(route+'/point',{method:'POST',body:{store,point,operation:b.dataset.op}});
      if(!page.isConnected)return;
      let job=r.job_id;
      if(!job){
        if(!await confirmDlg('Подтвердите восстановление',t('Писем')+' · '+fmtNum(r.planned)+' → '+r.selection.prefix))return;
        job=(await api(route+'/restore',{method:'POST',body:{selection:r.selection,token:r.token}})).job_id;
      }
      toast('Задание поставлено в очередь','#'+job);
    });
  }else{
    page.innerHTML=ctlTable(['Дата','Папка','Отправитель','Тема'],d.results.map(r=>[fmtDate(r.date),uesc(r.folder),
      uesc(r.sender||r.from),`<button class="btn ghost" data-mid="${Number(r.id)}">${uesc(r.subject,'Без темы')}</button>`]));
    ctlBind(page,'[data-mid]',async b=>{
      const r=await api(route+'/messages/'+b.dataset.mid);
      if(page.isConnected)modal(t('Письмо'),'<h3>'+uesc(r.subject,'—')+'</h3><pre translate="no" style="white-space:pre-wrap;overflow-wrap:anywhere">'+esc(r.text)+'</pre>',{wide:true});
    });
  }
  const nav=h(`<div class="btn-row">${offset?'<button class="btn" data-offset="-50">Назад</button>':''}
    ${d.more?'<button class="btn" data-offset="50">Далее</button>':''}</div>`);
  page.appendChild(nav);
  ctlBind(nav,'[data-offset]',b=>viewLimited(parent,gid,offset+Number(b.dataset.offset)));
}

async function viewSemantic(c) {
  const d=await api('/semantic');
  c.innerHTML=`<div class="rc-panel"><div class="card">
    <h3>Локальный поиск по смыслу</h3>
    ${d.enabled?`<p>В индексе · ${fmtNum(d.indexed)} / ${fmtNum(d.total)} · ${d.method==='ONNX'?'ONNX':'Словарь понятий'}</p>
      <form class="btn-row form-row" id="sem-form"><select id="sem-account" aria-label="Ящик"><option value="">Все ящики</option>${ctlOptions(d.accounts)}</select>
      <input type="search" id="sem-query" required maxlength="500" placeholder="Введите запрос" aria-label="Запрос">
      <button class="btn primary" id="sem-start">Найти</button><button type="button" class="btn" hidden id="sem-stop">Остановить</button></form>
      <div class="btn-row"><button class="btn" id="sem-index">Дополнить индекс</button><button class="btn ghost" id="sem-refresh">Обновить</button><a class="btn ghost" href="#/jobs">Очередь и задания</a></div>`:
      '<p>Включите search.semantic в конфигурации.</p>'}
    <div id="sem-info" role="status"></div></div><div id="sem-list"></div></div>`;
  if(!d.enabled)return;
  const panel=c.firstElementChild, form=$('#sem-form',panel), stop=$('#sem-stop',panel), start=$('#sem-start',panel);
  ctlBind(panel,'#sem-refresh',()=>viewSemantic(c));
  ctlBind(panel,'#sem-index',async()=>{await api('/semantic/index',{method:'POST'});toast('Задание поставлено в очередь');});
  form.onsubmit=async e=>{
    e.preventDefault();
    if(start.disabled)return;
    const query=$('#sem-query',panel).value.trim(),account_id=Number($('#sem-account',panel).value)||null;
    if(!query)return;
    const list=$('#sem-list',panel), info=$('#sem-info',panel), controller=new AbortController();
    const fields={body:'Текст письма',subject:'Тема',addrs:'Адреса',attach:'Вложения'};
    let after=0,count=0,best=[];
    start.disabled=true;stop.hidden=false;stop.onclick=()=>controller.abort();list.replaceChildren();info.textContent='';
    try{
      while(panel.isConnected && after!==null && !controller.signal.aborted){
        const r=await api('/semantic/find',{method:'POST',body:{query,account_id,after},signal:controller.signal});
        after=r.next;count+=r.examined;
        best=best.concat(r.items).sort((a,b)=>b.score-a.score||b.message_id-a.message_id).slice(0,25);
        info.textContent=t('Проверено писем')+' · '+fmtNum(count);
        list.innerHTML=best.map(m=>`<div class="card"><a href="#/mail?open=${Number(m.account_id)}.${Number(m.message_id)}">${uesc(m.subject,'Без темы')}</a>
          <p class="small muted">${fmtDate(m.date)} · ${uesc(m.folder)} · ${esc(fields[m.field])} · ${Number(m.score).toFixed(3)}</p>
          <p>${uesc(m.excerpt)}</p></div>`).join('');
      }
      if(!best.length && after===null)list.textContent=t('Ничего не найдено');
    }catch(err){if(err.name!=='AbortError')toastErr(err);}
    finally{
      if(after!==null)info.textContent+=' · '+t('Неполные данные');
      start.disabled=false;stop.hidden=true;
    }
  };
}
