/* Командные обращения. Модель и таблицы отчёта всегда строятся по явному действию. */
"use strict";

async function renderInsights(c){
  const meta=await api('/insights/meta');
  let seq=0, tab='board', focus='', page=0;
  const txt=(ru,en)=>uiLang()==='en'?en:ru;
  const label=(k,ru)=>uiLang()==='en'?({
    new:'New',working:'In progress',waiting:'Waiting for customer',forwarded:'Transferred',resolved:'Resolved',
    reopened:'Reopened',excluded:'Excluded',urgent:'Urgent',high:'High',normal:'Normal',low:'Low',
    day1:'Waiting 1+ days',day3:'Waiting 3+ days',day7:'Waiting 7+ days',owner:'Owner',department:'Department',
    priority:'Priority',mailbox:'Mailbox',state:'Status',day:'Day',month:'Month',total:'Requests',incoming:'Received',
    outgoing:'Sent',backlog:'Backlog',unassigned:'Unassigned',overdue:'Overdue',soon:'Due within an hour',
    escalated:'Escalated',repeat:'Repeat messages',answered_open:'Answered, unresolved',answered:'Answered',
    first_response_s:'Median first reply, s',first_business_s:'First reply, working s',p90_s:'First reply p90, s',
    customer_wait_s:'Median customer wait, s',resolution_s:'Median resolution, s',fcr:'Resolved on first reply',
    fcr_pct:'First contact resolution, %',reopen_pct:'Reopened, %',on_time:'On time',sla_total:'Assessed for SLA',
    sla_pct:'On time, %',flag_only:'Answered flag only',workload:'Messages',created:'Created',edited:'Updated'
  }[k]||ru):ru;
  const options=(pairs,selected='')=>pairs.map(([k,l])=>`<option value="${esc(k)}" ${String(k)===String(selected)?'selected':''}>${esc(l)}</option>`).join('');
  const named=(map,sel='')=>options(Object.entries(map).map(([k,v])=>[k,label(k,v)]),sel);
  const date=ts=>ts?fmtDate(new Date(ts*1000).toISOString()):'—';
  const stamp=ts=>ts==null?'':new Date(ts*1000-new Date(ts*1000).getTimezoneOffset()*60000).toISOString().slice(0,16);
  const run=fn=>async e=>{try{await fn(e);}catch(err){toastErr(err);}};
  const tabs={board:txt('Доска','Board'),report:txt('Отчёты','Reports'),analysis:txt('Анализ текста','Text analysis')};
  c.innerHTML=`<div class="card rp-filters"><div class="rp-frow">
    <div class="tabs">${Object.entries(tabs).map(([k,v])=>`<a href="#" data-tab="${k}">${v}</a>`).join('')}</div>
    <span style="flex:1"></span><button class="btn sm" id="ixRefresh">↻ ${txt('Пересчитать','Refresh')}</button></div>
    <form id="ixScope" class="rp-frow">
    <label>${txt('Период','Period')}<select name="days">${options([[0,txt('Всё время','All time')],...[7,30,90,365].map(n=>[n,n+txt(' дней',' days')])])}</select></label>
    <label>${label('department','Отдел')}<select name="department"><option value="">${txt('Все','All')}</option>${options(meta.departments.map(x=>[x,x]))}</select></label>
    <label>${label('mailbox','Ящик')}<select name="account_id"><option value="">${txt('Все','All')}</option>${options(meta.accounts.map(x=>[x.id,x.name]))}</select></label>
    <label>${label('owner','Ответственный')}<input type="text" name="owner" maxlength="100" list="ixOwners"></label>
    <datalist id="ixOwners">${options(meta.owners.map(x=>[x,x]))}</datalist>
    <label>${label('priority','Приоритет')}<select name="priority"><option value="">${txt('Все','All')}</option>${named(meta.priorities)}</select></label>
    <label>${label('state','Статус')}<select name="state"><option value="">${txt('Все','All')}</option>${named(meta.states)}</select></label>
    <button class="btn primary sm">${txt('Применить','Apply')}</button></form></div>
    <div id="ixBody" style="margin-top:16px" aria-live="polite"></div>`;
  const form=$('#ixScope',c), body=$('#ixBody',c);
  const scope=()=>Object.fromEntries(Array.from(new FormData(form)).filter(([,v])=>v!==''));
  const load=async()=>{
    const request=++seq;
    $$('[data-tab]',c).forEach(a=>a.classList.toggle('active',a.dataset.tab===tab));
    for(const name of ['owner','priority','state']) form.elements[name].parentElement.hidden=tab==='analysis';
    if(tab==='report' && form.elements.days.value==='0') form.elements.days.value='30';
    form.elements.days.options[0].disabled=tab==='report';
    body.innerHTML='<div class="empty"><div class="spinner"></div></div>';
    if(tab==='report') return buildReport();
    if(tab==='analysis') return analysisForm();
    const result=await api('/insights/board?'+new URLSearchParams({...scope(),focus,offset:page*100}));
    if(seq===request&&c.isConnected) drawBoard(result);
  };
  $$('[data-tab]',c).forEach(a=>a.onclick=run(async e=>{
    e.preventDefault(); tab=a.dataset.tab; focus='';page=0; await load();
  }));
  form.onsubmit=run(async e=>{e.preventDefault(); page=0;await load();});
  $('#ixRefresh',c).onclick=run(async e=>{
    const btn=e.currentTarget;btn.disabled=true;
    try{
      await api('/insights/refresh',{method:'POST'});
      const fresh=await api('/insights/meta');
      for(const field of ['department','owner']){
        const pairs=fresh[field==='owner'?'owners':'departments'].map(x=>[x,x]);
        if(field==='owner') $('#ixOwners',c).innerHTML=options(pairs);
        else form.elements.department.innerHTML=`<option value="">${txt('Все','All')}</option>`+options(pairs,form.elements.department.value);
      }
      await load();
    }finally{btn.disabled=false;}
  });

  function drawBoard(d){
    const keys=['backlog','unassigned','overdue','soon','escalated','day1','day3','day7','repeat','answered_open','forwarded','reopened'];
    const stages=scope().state?[scope().state]:['new','working','forwarded','waiting','reopened','resolved'];
    const counts=d.counts;
    const card=x=>`<button draggable="true" data-card="${x.id}" class="card" style="width:100%;text-align:left;color:var(--text);cursor:pointer;padding:12px;margin-bottom:10px;border-left:4px solid ${x.overdue?'var(--danger)':x.soon?'#d98a00':'var(--primary)'};overflow-wrap:anywhere">
      <span class="muted small">#${x.id} · ${esc(label(x.priority,meta.priorities[x.priority]))} ${x.escalated?' · ⚑':''}</span>
      <strong style="display:block;margin:6px 0">${uesc(trunc(x.subject,100),txt('Без темы','No subject'))}</strong>
      <div class="small">${uesc(x.peer)}</div><div class="muted small">${uesc(x.department)} · ${uesc(x.owner,txt('Не назначен','Unassigned'))}</div>
      <div class="small ${x.overdue?'rp-red':''}" style="margin-top:9px">${x.remaining_s==null?date(x.opened):txt(x.overdue?'Просрочка ':'Осталось ',x.overdue?'Overdue by ':'Due in ')+fmtDur(Math.abs(x.remaining_s))}</div></button>`;
    const lane=k=>{
      const items=d.items.filter(x=>x.state===k);
      return `<section data-lane="${k}" class="ix-lane"><h3 style="margin-bottom:12px">${esc(label(k,meta.states[k]))} · ${items.length}</h3>${items.map(card).join('')}</section>`;
    };
    body.innerHTML=`<div class="card" style="margin-bottom:14px">
      <div class="btn-row"><button data-focus="" class="btn sm ${!focus?'primary':''}">${txt('Все','All')} · ${d.total}</button>
      ${keys.map(k=>`<button data-focus="${k}" class="btn sm ${focus===k?'primary':''}">${label(k,meta.metrics[k])} · ${counts[k]||0}</button>`).join('')}</div>
      <div class="small muted" style="margin-top:12px">${txt('По всем письмам выбранных ящиков','All messages in scope')} · ${d.coverage.indexed} / ${d.coverage.total}
      ${!d.complete?` · ⚠ ${txt('Данные неполные','Incomplete data')} · <a href="#/replies">${txt('Индекс ответов','Reply index')}</a> · ${txt('Связей в очереди','Links queued')} ${d.pending}`:''}</div>
      ${d.brief?`<details style="margin-top:10px"><summary>${txt('Утренняя сводка всех отделов','Morning brief for all departments')} · ${esc(d.brief.day)}</summary>
      ${d.brief.totals.map(x=>`<p>${uesc(x.department)} — ${keys.slice(0,4).map(k=>label(k,meta.metrics[k])+' '+x[k]).join(' · ')}</p>`).join('')}</details>`:''}</div>
      <div class="btn-row" style="margin-bottom:12px">${page?`<button id="ixPrev" class="btn sm">← ${txt('Назад','Back')}</button>`:''}
      ${d.total>100?`<span>${page*100+1}–${page*100+d.items.length} / ${d.total}</span>`:''}
      ${d.total>(page+1)*100?`<button id="ixNext" class="btn sm">${txt('Далее','Next')} →</button>`:''}</div>
      ${d.items.length?`<div class="ix-board">${stages.map(lane).join('')}</div>`:
      `<div class="card empty">${txt('Обращений по этому отбору нет. Проверьте индекс ответов и нажмите «Пересчитать».','No requests match. Check the reply index and refresh.')}</div>`}`;
    $$('[data-focus]',body).forEach(b=>b.onclick=run(()=>{focus=b.dataset.focus;page=0;return load();}));
    const prev=$('#ixPrev',body), next=$('#ixNext',body);
    if(prev)prev.onclick=run(()=>{page--;return load();});
    if(next)next.onclick=run(()=>{page++;return load();});
    let moving=null;
    $$('[data-card]',body).forEach(el=>{
      const x=d.items.find(v=>v.id===Number(el.dataset.card));
      el.onclick=run(()=>openCard(x.id));
      el.ondragstart=e=>{moving=x;e.dataTransfer.setData('text/plain',String(x.id));};
      el.ondragend=()=>{moving=null;};
    });
    $$('[data-lane]',body).forEach(el=>{
      el.ondragover=e=>{if(moving)e.preventDefault();};
      el.ondrop=run(async e=>{
        e.preventDefault();const x=moving; moving=null;
        if(!x||el.dataset.lane===x.state)return;
        if(el.dataset.lane==='forwarded')return openCard(x.id,'forwarded');
        await api('/insights/cards/'+x.id,{method:'PATCH',body:{revision:x.revision,state:el.dataset.lane}});
        await load();
      });
    });
  }

  async function openCard(id,preset){
    const d=await api('/insights/cards/'+id), x=d.card;
    if(!c.isConnected)return;
    const box=modal('#'+id+' · '+trunc(d.messages[0]?.subject,90),`
      <div class="an-toolbar">
        <label>${label('owner','Ответственный')}<input type="text" maxlength="100" list="ixOwners" id="ixOwner" value="${esc(x.owner)}"></label>
        <label>${label('state','Статус')}<select id="ixState">${named(meta.states,preset||x.state)}</select></label>
        <label>${label('priority','Приоритет')}<select id="ixPriority">${named(meta.priorities,x.priority)}</select></label>
        <label>${txt('Контрольная дата в вашем часовом поясе','Follow-up in your time zone')}<input type="datetime-local" id="ixDue" value="${stamp(x.due_at)}"></label>
        <label>${x.business?txt('SLA, рабочие часы','SLA, working hours'):txt('SLA, часы','SLA, hours')}<input type="number" min="0.25" max="8760" step="any" id="ixSla" value="${x.sla_seconds/3600}"></label>
      </div><div class="small muted">${txt('Первый ответ','First reply')} · ${fmtDur(x.first_response_s)} · ${txt('Решение','Resolution')} · ${fmtDur(x.resolution_s)} · ${txt('Клиент ждал','Customer wait')} · ${fmtDur(x.customer_wait_s)}</div>
      <h3 style="margin-top:16px">${txt('Переписка','Conversation')}</h3>
      ${d.messages.map((s,i)=>`<p><button class="btn sm" data-mail="${i}">${s.dir===1?'↙':'↗'} ${date(s.ts)}</button> ${uesc(s.peer)} · ${uesc(trunc(s.subject,120))}</p>`).join('')}
      <details><summary>${txt('История','History')}</summary>${d.events.map(v=>`<p class="small">${date(v.at_ts)} · ${uesc(v.actor)} · ${esc(label(v.action,v.action))} ${uesc(v.detail)}</p>`).join('')}</details>`,
      {wide:true,footer:`<button id="ixEscalate" class="btn">⚑ ${txt('Эскалация','Escalate')}</button><button class="btn primary" id="ixSave">${txt('Сохранить','Save')}</button>`});
    $$('[data-mail]',box.body).forEach(b=>b.onclick=()=>{const s=d.messages[b.dataset.mail];box.close();openMailMessage(s.account_id,s.id,s.folder);});
    const save=async escalate=>{
      const due=$('#ixDue',box.body).value;
      const changes={revision:x.revision,state:$('#ixState',box.body).value,priority:$('#ixPriority',box.body).value,
        owner:$('#ixOwner',box.body).value,due_at:due?Math.trunc(new Date(due).getTime()/1000):null,
        sla_hours:Number($('#ixSla',box.body).value)};
      if(escalate)changes.escalate=true;
      await api('/insights/cards/'+id,{method:'PATCH',body:changes});box.close();await load();
    };
    $('#ixSave',box.foot).onclick=run(()=>save(false));
    $('#ixEscalate',box.foot).onclick=run(()=>save(true));
  }


  function analysisForm(){
    body.innerHTML=`<div class="card"><form class="an-toolbar" id="ixText">
      <input name="query" type="text" style="flex:1" maxlength="500" placeholder="${txt('Поиск по смыслу или всем темам','Search by meaning or leave empty')}">
      <select name="only">${options([['',txt('Все письма','All messages')],['urgent',txt('Срочные','Urgent')],['negative',txt('Недовольство','Negative feedback')],['lost',txt('Риск потери заявки','At risk')],['promise',txt('Обещания','Commitments')],['check',txt('Проверьте срок обещания','Check missed deadlines')]])}</select>
      <button class="btn primary">${txt('Проанализировать','Analyze')}</button></form>
      <p class="muted small">${esc(meta.model)} · ${txt('Локально, без отправки текстов наружу. До 300 последних писем. Выводы предварительные, проверьте цитаты в оригинале.','Processed locally, up to 300 recent messages. Check suggested labels and excerpts against the source.')}</p>
      <div id="ixResults" style="margin-top:16px"></div></div>`;
    $('#ixText',body).onsubmit=run(async e=>{
      e.preventDefault(); const control=e.currentTarget, result=$('#ixResults',body), button=$('button',control);
      const data=Object.fromEntries(new FormData(control)), fields=scope();
      button.disabled=true;
      try{
        const r=await api('/insights/analysis',{method:'POST',body:{...data,department:fields.department,account_id:fields.account_id,days:fields.days}});
        const tone={mixed:txt('Смешанная','Mixed'),positive:txt('Положительная','Positive'),negative:txt('Негативная','Negative')};
        const confidence={unknown:'—',medium:txt('Средняя','Medium'),low:txt('Низкая','Low')};
        result.innerHTML=`<div class="muted small">${txt('Писем с текстом','With body text')} ${r.with_body} / ${r.examined}
          · ${txt('Показано','Shown')} ${r.items.length} / ${r.matched} · ${esc(r.method)}
          ${r.truncated?' · '+txt('Выборка ограничена','Sample limited'):''}</div>
          <p>${Object.entries(r.topics).map(([topic,v])=>esc(topic)+' · '+v).join('  /  ')}</p>
          ${r.items.map((x,i)=>`<article style="padding:14px 0;border-top:1px solid var(--border)">
            <div class="btn-row"><button class="btn sm" data-source="${i}">↗ ${date(x.ts)}</button><button data-case="${x.card_id}" class="btn ghost sm">#${x.card_id}</button>
            <b>${uesc(trunc(x.subject,120))}</b></div>
            <p class="small">${[x.topic||txt('Тема не определена','No topic'),txt('Уверенность','Confidence')+' · '+confidence[x.confidence],tone[x.tone],x.urgent?txt('Срочно','Urgent'):'',x.lost?txt('Нет владельца и ответа три дня','Unassigned for 3+ days'):'',x.similarity!=null?txt('Сходство','Similarity')+' '+x.similarity:''].filter(Boolean).map(esc).join(' · ')}</p>
            <p>${uesc(x.summary)}</p><div class="muted small">${uesc([...x.amounts,...x.dates,...x.details].join(' · '))}</div>
            ${x.promises.map(p=>`<p class="${p.check?'rp-red':''}">${p.check?'⚑ '+txt('Проверить','Review'):txt('Обещание','Commitment')} · ${uesc(p.text)}</p>`).join('')}
          </article>`).join('')}`;
        $$('[data-source]',result).forEach(b=>b.onclick=()=>{const s=r.items[b.dataset.source];openMailMessage(s.account_id,s.message_id,s.folder);});
        $$('[data-case]',result).forEach(b=>b.onclick=run(()=>openCard(b.dataset.case)));
      }finally{button.disabled=false;}
    });
  }

  async function buildReport(){
    body.innerHTML=`<div class="card">
      <form id="ixBuilder"><div class="an-toolbar">
        <label>${txt('Группировка','Group by')} <select name="group_by">${named(meta.groups,'department')}</select></label>
        <label>${txt('С','From')} <input type="date" name="date_from"></label>
        <label>${txt('По','To')} <input type="date" name="date_to"></label>
        <button class="btn primary">${txt('Построить','Run report')}</button>
      </div><details><summary>${txt('Показатели отчёта','Report metrics')}</summary>
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:8px;padding:16px 0">
      ${Object.entries(meta.metrics).map(([k,v])=>`<label><input type="checkbox" name="metrics" value="${k}" ${meta.defaults.includes(k)?'checked':''}> ${esc(label(k,v))}</label>`).join('')}</div></details></form>
      <div id="ixReport" style="margin-top:14px"></div></div><div id="ixSchedules" class="card" style="margin-top:14px"></div>`;
    const builder=$('#ixBuilder',body), panel=$('#ixReport',body), schedules=$('#ixSchedules',body);
    let generation=0;
    const build=async()=>{
      const rev=++generation;
      const fd=new FormData(builder);
      const metrics=fd.getAll('metrics');
      if(!metrics.length){toast(txt('Выберите показатели','Select metrics'),'','warn');return;}
      const fields=scope(), days=Number(fields.days), group_by=fd.get('group_by');
      delete fields.days;
      if(fields.account_id)fields.account_id=Number(fields.account_id);
      const filters={...fields,group_by,metrics};
      const params=new URLSearchParams({...filters,days,metrics:metrics.join(','),date_from:fd.get('date_from'),date_to:fd.get('date_to')});
      const url='/insights/report?'+params, d=await api(url);
      if(rev!==generation || !panel.isConnected)return;
      const val=(row,key)=>row?.[key]==null?'—':Number(row[key]).toLocaleString(UI_LOCALE,{maximumFractionDigits:1});
      const total=txt('Всего','Total'), calendar=['day','month'].includes(group_by);
      const current=new Set(d.rows.map(row=>row.group));
      const rows=[...d.rows,...d.previous_rows.filter(x=>!current.has(x.group)).map(x=>({group:x.group}))];
      const periodTable=(items,summary,compare=false)=>{
        const data=[...items,{group:total,...summary}];
        const header=d.columns.map((col,i)=>`<th>${esc(label(i?col.key:group_by,col.title))}</th>`).join('');
        const lines=data.map((row,i)=>{
          const prev=i===items.length?d.previous:previous.get(row.group);
          const cells=metrics.map(k=>`<td>${val(row,k)}${compare?`<div class="muted small">${val(prev,k)}</div>`:''}</td>`).join('');
          return `<tr><th>${uesc(row.group)}</th>${cells}</tr>`;
        }).join('');
        return `<div class="table-wrap"><table class="tbl"><thead><tr>${header}</tr></thead><tbody>${lines}</tbody></table></div>`;
      };
      const previous=new Map(d.previous_rows.map(x=>[x.group,x]));
      panel.innerHTML=`<div class="an-toolbar">
        ${['xlsx','pdf','csv'].map(fmt=>`<a class="btn sm" href="/api${esc(url)}&amp;format=${fmt}" download>↓ ${fmt.toUpperCase()}</a>`).join('')}
        <button class="btn sm" id="ixSchedule">${txt('Настроить рассылку','Schedule report')}</button>
        <span class="small muted">${date(d.since)} — ${date(d.until)} · ${d.complete?'':txt('Данные неполные','Incomplete data')}</span></div>
        <select id="ixMetric">${options(metrics.map(k=>[k,label(k,meta.metrics[k])]))}</select>
        <div id="ixBars" style="margin:12px 0"></div>
        ${calendar?`<h3>${txt('Выбранный период','Selected period')}</h3>${periodTable(d.rows,d.summary)}
          <h3>${txt('Предыдущий период','Previous period')}</h3>${periodTable(d.previous_rows,d.previous)}`:
          `<p class="muted small">${txt('По дате открытия обращения. Второе число в строке относится к предыдущему периоду той же длины.','Grouped by opening date. Second values refer to the preceding period of equal duration.')}</p>
          ${periodTable(rows,d.summary,true)}`}
        <p class="small muted">SLA · ${d.summary.on_time} / ${d.summary.sla_total} · ${txt('Расчёт','Calculated')} ${date(d.as_of)}</p>`;
      const pick=$('#ixMetric',panel);
      const draw=()=>{
        chartHBars($('#ixBars',panel), d.rows.slice(0,20).map(row=>({label:row.group,value:row[pick.value]||0})),
          {raw:true,height:Math.max(100,Math.min(20,d.rows.length)*26),labelChars:28});
      };
      pick.onchange=draw; draw();
      $('#ixSchedule',panel).onclick=()=>scheduleForm(filters,days);
    };
    async function listSchedules(){
      const d=await api('/reports/schedules');
      schedules.innerHTML=`<h3>${txt('Рассылки','Scheduled reports')} · ${esc(meta.timezone)}</h3>
        ${d.items.map(x=>`<div class="an-toolbar"><b>${uesc(x.name)}</b> ${uesc(x.recipients)} · ${x.cadence==='weekly'?txt('По понедельникам','Mondays'):txt('Ежедневно','Daily')} ${String(x.hour).padStart(2,'0')}:${String(x.minute).padStart(2,'0')}
          <span class="muted small">${esc(x.format)} · ${uesc(x.last_error||x.last_sent)}</span>
          <button class="btn sm danger" data-remove="${x.id}">${txt('Отключить','Disable')}</button></div>`).join('')||txt('Рассылки не настроены','No scheduled reports')}`;
      $$('[data-remove]',schedules).forEach(button=>button.onclick=run(async()=>{
        if(!await confirmDlg(txt('Отключить рассылку','Disable delivery'),txt('Отчёт больше не будет отправляться.','The report will no longer be sent.')))return;
        await api('/reports/schedules/'+button.dataset.remove,{method:'DELETE'});await listSchedules();
      }));
    }
    function scheduleForm(filters,days){
      const box=modal(txt('Рассылка отчёта','Schedule report'),`
        <form id="ixSend" class="an-toolbar">
        <label>${txt('Название','Name')}<input required type="text" name="name" maxlength="100"></label>
        <label>${txt('Адреса через запятую','Recipients, comma-separated')}<input required type="email" multiple name="recipients"></label>
        <label>${txt('Повтор','Repeat')}<select name="cadence">${options([['daily',txt('Ежедневно','Daily')],['weekly',txt('По понедельникам','Mondays')]])}</select></label>
        <label>${txt('Время','Time')} · ${esc(meta.timezone)}<input name="clock" type="time" value="08:00" required></label>
        <label>${txt('Предыдущие полные дни','Previous full days')}<input type="number" required name="days" min="1" max="365" value="${Math.min(days,365)}"></label>
        <label>${txt('Формат','Format')}<select name="format">${options([['both','PDF + Excel'],['pdf','PDF'],['xlsx','Excel']])}</select></label>
        <p class="muted small">${txt('Используются фильтры последнего отчёта. Проверьте получателей перед включением.','Uses the latest report filters. Review recipients before enabling.')}</p>
        <button class="btn primary">${txt('Включить рассылку','Enable scheduled delivery')}</button></form>`);
      $('#ixSend',box.body).onsubmit=run(async e=>{
        e.preventDefault();const data=Object.fromEntries(new FormData(e.currentTarget));
        const [hour,minute]=data.clock.split(':').map(Number);delete data.clock;
        const submit=$('button',e.currentTarget);submit.disabled=true;
        try{
          await api('/reports/schedules',{method:'POST',body:{...data,days:Number(data.days),hour,minute,filters}});
          box.close();await listSchedules();
        }finally{submit.disabled=false;}
      });
    }
    builder.onsubmit=run(async e=>{e.preventDefault();await build();});
    await Promise.all([build(),listSchedules()]);
  }
  await load();
}
