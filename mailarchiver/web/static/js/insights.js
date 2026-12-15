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
    sla_pct:'On time, %',flag_only:'Answered flag only',workload:'Messages',created:'Created',edited:'Updated',
    forgotten:'No owner for 3+ days',peer:'Customer',domain:'Customer domain',responder:'First responder',reply_department:'Responding department',
    overdue_pct:'Open and overdue, %',transfers:'Number of transfers',unanswered:'Waiting on team',
    mean_response_s:'Mean time to first reply, s',max_response_s:'Longest time to first reply, s'
  }[k]||ru):ru;
  const options=(pairs,selected='')=>pairs.map(([k,l])=>`<option value="${esc(k)}" ${String(k)===String(selected)?'selected':''}>${esc(l)}</option>`).join('');
  const named=(map,sel='')=>options(Object.entries(map).map(([k,v])=>[k,label(k,v)]),sel);
  const date=ts=>ts?fmtDate(new Date(ts*1000).toISOString()):'—';
  const stamp=ts=>ts==null?'':new Date(ts*1000-new Date(ts*1000).getTimezoneOffset()*60000).toISOString().slice(0,16);
  const run=fn=>async e=>{try{await fn(e);}catch(err){toastErr(err);}};
  const tabs={board:txt('Доска','Board'),clients:txt('Клиенты','Customers'),workload:txt('Нагрузка','Workload'),
    report:txt('Отчёты','Reports'),analysis:txt('Анализ текста','Text analysis')};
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
    for(const name of ['owner','priority','state']){
      const field=form.elements[name];
      field.disabled=field.parentElement.hidden=!['report','board'].includes(tab);
    }
    if(['report','workload','clients'].includes(tab) && form.elements.days.value==='0') form.elements.days.value='30';
    form.elements.days.options[0].disabled=['report','workload','clients'].includes(tab);
    body.innerHTML='<div class="empty"><div class="spinner"></div></div>';
    if(tab==='report') return buildReport();
    if(tab==='clients') return clientsForm();
    if(tab==='workload') return workloadForm();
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
    const keys=['backlog','unassigned','overdue','soon','escalated','forgotten','day1','day3','day7','repeat','answered_open','forwarded','reopened'];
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
      <div class="btn-row" style="margin:16px 0"><h3>${txt('Переписка','Conversation')}</h3>
        <button class="btn sm" id="ixClient">${txt('Карточка клиента','Customer profile')}</button></div>
      ${d.messages.map((s,i)=>`<p><button class="btn sm" data-mail="${i}">${s.dir===1?'↙':'↗'} ${date(s.ts)}</button> ${uesc(s.peer)} · ${uesc(trunc(s.subject,120))}</p>`).join('')}
      ${x.state==='excluded'?'':`<details style="margin:14px 0"><summary>${txt('Похожие решённые обращения','Similar resolved requests')}</summary>
        <p class="muted small">${txt('Сравниваем первые входящие во всех подходящих решённых обращениях. Условия отбора применяются к найденным карточкам. Проверьте источник перед использованием ответа.','Compares opening messages across all matching resolutions. Filters apply to matching requests. Verify the source before using a response.')}</p>
        <form class="an-toolbar" id="ixSimilar">
          <label>${txt('Решены за','Resolved within')}<select name="days">${options([[0,txt('Всё время','All time')],...[30,90,365].map(n=>[n,n+txt(' дней',' days')])])}</select></label>
          <label>${txt('Ящик','Mailbox')}<select name="account_id">${options([['',txt('Все','All')],...meta.accounts.map(a=>[a.id,a.name])])}</select></label>
          <label>${txt('Отдел','Department')}<select name="department">${options([['',txt('Все','All')],...meta.departments.map(n=>[n,n])])}</select></label>
          <label><input type="checkbox" name="require_reply"> ${txt('Только с ответом','With a reply')}</label>
          <label><input type="checkbox" name="with_text"> ${txt('Искать и в тексте','Include body text')}</label>
          <button class="btn sm primary">${txt('Найти похожие','Find similar')}</button></form>
        <div id="ixSimilarResults" aria-live="polite"></div></details>`}
      <details><summary>${txt('История','History')}</summary>${d.events.map(v=>`<p class="small">${date(v.at_ts)} · ${uesc(v.actor)} · ${esc(label(v.action,v.action))} ${uesc(v.detail)}</p>`).join('')}</details>`,
      {wide:true,footer:`<button id="ixEscalate" class="btn">⚑ ${txt('Эскалация','Escalate')}</button><button class="btn primary" id="ixSave">${txt('Сохранить','Save')}</button>`});
    $$('[data-mail]',box.body).forEach(b=>b.onclick=()=>{const s=d.messages[b.dataset.mail];box.close();openMailMessage(s.account_id,s.id,s.folder);});
    const lookup=$('#ixSimilar',box.body);
    if(lookup){
      const pane=$('#ixSimilarResults',box.body);
      let sequence=0;
      lookup.oninput=()=>{sequence++;pane.replaceChildren();};
      lookup.onsubmit=run(async e=>{
        e.preventDefault();
        const rev=++sequence, button=$('button',lookup), controls=lookup.elements;
        const query={days:Number(controls.days.value),account_id:Number(controls.account_id.value)||null,
          department:controls.department.value,require_reply:controls.require_reply.checked,with_text:controls.with_text.checked};
        button.disabled=true;pane.replaceChildren();
        try{
          const r=await api('/insights/cards/'+id+'/similar',{method:'POST',body:query});
          if(!pane.isConnected||sequence!==rev)return;
          const sources=[];
          const link=(item,title)=>{
            const index=sources.push(item)-1;
            return `<div><button class="btn sm" data-match-source="${index}">${title} · ${date(item.ts)}</button>
              ${uesc(item.subject,'—')}${item.excerpt?`<p>${uesc(item.excerpt)}</p>`:''}</div>`;
          };
          pane.innerHTML=`<p class="muted small">${r.method==='rules'?'':esc(r.method)+' · '}${txt('Сравнили','Compared')} ${r.examined}
            · ${txt('С текстом','With body')} ${r.with_body} · ${txt('Показано','Shown')} ${r.items.length} / ${r.matched}
            ${r.truncated?' · '+txt('Выборка ограничена','Sample limited'):''}</p>
            ${query.with_text&&!r.with_text?`<p class="rp-red small">${txt('Тела писем недоступны. Учтены темы.','Body text unavailable. Only subjects used.')}</p>`:''}
            ${link(r.source,txt('Исходный вопрос','Original request'))}
            ${r.items.map(hit=>`<article style="border-top:1px solid var(--border);padding:12px 0;overflow-wrap:anywhere">
              <button class="btn sm" data-related="${hit.card_id}">#${hit.card_id}</button>
              ${uesc(hit.department)} · ${txt('Решено','Resolved')} ${date(hit.closed_at)} · ${txt('Сходство','Similarity')} ${hit.similarity}
              <p class="muted small">${hit.topics.length?txt('Общие темы','Shared topics')+' · '+uesc(hit.topics.join(', '))+' ':''}
                ${hit.words.length?txt('Общие основы слов','Related words')+' · '+uesc(hit.words.join(', ')):''}
                ${!hit.words.length&&!hit.topics.length?txt('Сходство по модели без совпадений слов','Model similarity without matching words'):''}</p>
              ${link(hit.question,txt('Вопрос','Question'))}
              ${hit.answer?link(hit.answer,txt('Последний ответ до решения','Last reply before resolution')):txt('Ответ в архиве отсутствует','No archived reply')}
            </article>`).join('')||noData()}`;
          $$('[data-match-source]',pane).forEach(b=>b.onclick=()=>{
            const m=sources[b.dataset.matchSource];box.close();openMailMessage(m.account_id,m.message_id,m.folder);
          });
          $$('[data-related]',pane).forEach(b=>b.onclick=run(()=>{box.close();return openCard(b.dataset.related);}));
        }finally{button.disabled=false;}
      });
    }
    const save=async escalate=>{
      const due=$('#ixDue',box.body).value;
      const changes={revision:x.revision,state:$('#ixState',box.body).value,priority:$('#ixPriority',box.body).value,
        owner:$('#ixOwner',box.body).value,due_at:due?Math.trunc(new Date(due).getTime()/1000):null,
        sla_hours:Number($('#ixSla',box.body).value)};
      if(escalate)changes.escalate=true;
      await api('/insights/cards/'+id,{method:'PATCH',body:changes});box.close();await load();
    };
    $('#ixSave',box.foot).onclick=run(()=>save(false));
    $('#ixClient',box.body).onclick=run(()=>{box.close();return openProfile(id);});
    $('#ixEscalate',box.foot).onclick=run(()=>save(true));
  }


  const clientLabels={
    dormant:txt('Давно не пишут','Inactive'),
    risk:txt('Требуют внимания','Needs attention'),
    repeat:txt('Несколько обращений','Multiple requests'),
    silent:txt('Пауза после прошлого периода','Silent since last period'),
    lost:txt('Ждут ответа от 7 дней','Waiting for 7+ days'),
    open_complaint:txt('Непроверенные жалобы','Unreviewed complaints'),
    unanswered:txt('Ждут ответа','Waiting for reply'),
    forgotten:txt('Без владельца от 3 дней','Unassigned for 3+ days'),
    complaint:txt('Жалобы','Complaints'),
    repeat_complaint:txt('Повторные жалобы','Repeated complaints'),
    delay:txt('Просрочка ответа','Reply overdue'),
    unresolved:txt('Нерешённые жалобы','Unresolved complaints'),
    leaving:txt('Возможный отказ от услуг','Possible cancellation'),
    evidence:txt('Есть письмо для сверки','Possible follow-up'),
    offer:txt('Предложения без ответа','Unanswered offers'),
    promise:txt('Обещания','Promises'),
    review:txt('Проверить срок','Review due date')
  };
  const delayLabels={sla:txt('Превышен срок ответа','Reply SLA missed'),
    deadline:txt('Прошла контрольная дата','Deadline passed'),owner:txt('Нет владельца','Unassigned'),
    handoff:txt('Была передача','Transferred previously'),reopened:txt('Открывали повторно','Reopened previously')};
  const evidenceLink=(p,i,j)=>p.evidence?`<button class="btn sm" data-followup="${i}" data-promise="${j}">${txt('Сверить с письмом от ','Check against message on ')}${date(p.evidence.ts)}</button>`:'';
  const linkFollowUps=(parent,rows,box)=>$$('[data-followup]',parent).forEach(b=>b.onclick=()=>{
    const m=rows[b.dataset.followup].promises[b.dataset.promise].evidence;
    if(box)box.close();
    openMailMessage(m.account_id,m.message_id,m.folder);
  });
  const clientOptions=keys=>options([['',txt('Все','All')],...keys.map(k=>[k,clientLabels[k]])]);
  const dataTable=(head,rows)=>`<div class="table-wrap an-card"><table class="tbl"><thead><tr>${head.map(h=>`<th style="overflow-wrap:normal">${esc(h)}</th>`).join('')}</tr></thead>
    <tbody>${rows.map(cells=>`<tr>${cells.map(cell=>`<td>${cell}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
  const staffNote=d=>d.estimated_staff?`<p class="muted small">${txt('Часть писем старше истории назначений. Для них показано первое известное назначение ящика.','Some messages predate staff records. The earliest known mailbox assignment is shown for them.')}</p>`:'';
  const noData=()=>`<p class="muted small">${txt('Нет данных по выбранным условиям.','No matching results.')}</p>`;
  const incomplete=d=>d.complete?'':`<p class="rp-red small">⚠ ${txt('Данные неполные. Проверьте индекс ответов.','Incomplete data. Check the reply index.')}</p>`;
  const clientSignals=x=>{
    const counts={unanswered:x.unanswered,forgotten:x.forgotten,complaint:x.complaints,
      open_complaint:x.open_complaints,unresolved:x.unresolved,delay:x.delay,offer:x.offers,
      promise:x.promises,review:x.review,evidence:x.evidence,leaving:x.leaving};
    const risks=x.risks||[];
    const keys=['dormant','repeat'].filter(k=>x[k]).concat(Object.keys(counts).filter(k=>counts[k]&&!risks.includes(k)));
    const signal=k=>esc(clientLabels[k])+(counts[k]?' · '+counts[k]:'');
    return [
      risks.length?`<span style="font-weight:600">⚑ ${risks.map(signal).join(' / ')}</span>`:'',
      keys.length?`<span class="muted small" style="display:flex;flex-wrap:wrap;gap:5px 14px;margin:5px 0">
        ${keys.map(k=>`<span>${signal(k)}</span>`).join('')}</span>`:''
    ].filter(Boolean).join('')||'—';
  };

  async function clientsForm(){
    body.innerHTML=`<div class="card"><form id="ixClients" class="an-toolbar rp-frow">
      <label>${txt('Сводка','Group by')}<select name="view">${options([['contacts',txt('Адреса','Addresses')],['domains',txt('Компании по домену','Companies by domain')]])}</select></label>
      <label>${txt('Домен целиком','Exact domain')}<input name="domain" type="text" maxlength="256" autocomplete="off" placeholder="example.org"></label>
      <label>${txt('Часть адреса','Email contains')}<input name="query" type="text" maxlength="256" autocomplete="off"></label>
      <label>${txt('Показать','Show')}<select name="focus">${clientOptions(['risk','lost','repeat','silent','unanswered','forgotten','dormant','repeat_complaint','open_complaint','unresolved','delay','leaving','offer','promise','review','evidence'])}</select></label>
      <label>${txt('Пауза в днях','Inactive days')}<input type="number" name="idle_days" style="background:var(--bg-elev);color:var(--text);border:1px solid var(--border);border-radius:var(--radius-sm);width:6rem" min="1" max="3650" value="30" required></label>
      <label><input type="checkbox" name="with_text"> ${txt('Искать и в тексте','Include body text')}</label>
      <button class="btn primary">${txt('Найти','Search')}</button></form>
      <p class="muted small">${txt('Ящик и отдел отбирают клиентов. Показатели и история охватывают все ящики. Период влияет на сравнение активности. Отметки по темам и доступным текстам требуют проверки.','Mailbox and department select customers. Metrics and history cover all mailboxes. The period controls activity comparison. Review flags against original messages.')}</p>
      <details style="margin-bottom:12px"><summary>${txt('Как читать сводку','Reading the summary')}</summary>
        <p class="muted small">${txt('Домен объединяет отобранные адреса, в том числе на общедоступных почтовых сервисах. Один домен может принадлежать разным организациям.','A domain groups matching addresses. Shared email providers may cover many organisations.')}</p>
        <p class="muted small">${txt('Флаг внимания появляется при возможном отказе от услуг, просрочке ответа, ожидании от 7 дней, от 3 дней без владельца, двух непроверенных жалобах, истёкшем сроке обещания, предложении без ответа или паузе после входящих за предыдущий период. Причины указаны в профиле.','A flag indicates possible cancellation, a missed deadline, a wait of 7+ days or 3+ days without an owner, two unreviewed complaints, a promise due for review, an unanswered offer or no activity after a previous period with inbound mail. See the profile for reasons.')}</p>
      </details><div id="ixContacts"></div></div>`;
    const controls=$('#ixClients',body), pane=$('#ixContacts',body), cursors=[null];
    let generation=0;
    const search=async()=>{
      const rev=++generation;
      const query={...scope(),...Object.fromEntries(new FormData(controls)),after:cursors[cursors.length-1],with_text:controls.elements.with_text.checked};
      const companies=query.view==='domains';
      query.by_domain=companies;delete query.view;
      pane.innerHTML='<div class="empty"><div class="spinner"></div></div>';
      let d;
      try{ d=await api('/insights/clients',{method:'POST',body:query}); }
      catch(e){ if(rev===generation)pane.innerHTML=noData(); throw e; }
      if(rev!==generation||!pane.isConnected)return;
      const cols=companies?[txt('Домен','Domain'),txt('Адреса','Addresses'),txt('Последнее письмо','Last activity'),
        txt('Текущий период','Selected period'),txt('Предыдущий период','Previous period'),txt('Обращения','Requests'),
        clientLabels.unanswered,clientLabels.lost,clientLabels.repeat,clientLabels.complaint,clientLabels.review,clientLabels.risk]:
        [txt('Адрес','Customer'),txt('Последнее письмо','Last activity'),txt('Текущий период','Selected period'),
        txt('Предыдущий период','Previous period'),txt('Изменение','Change'),txt('Обращения','Requests'),txt('Сигналы','Indicators')];
      const rows=companies?d.items.map((x,i)=>[`<button class="btn sm" data-domain="${i}">${uesc(x.domain)}</button>`,
        x.contacts,date(x.last),x.current,x.previous,x.cards,x.unanswered,x.lost,x.repeat,x.complaints,x.review,x.risk]):
        d.items.map(x=>[`<button class="btn sm" data-client="${x.anchor}">${uesc(x.peer)}</button>`,date(x.last),
        x.current,x.previous,((x.current>x.previous)?'+':'')+(x.current-x.previous),x.cards,clientSignals(x)]);
      pane.innerHTML=incomplete(d)+(query.with_text&&!d.with_text?`<p class="rp-red small">${txt('Тела писем недоступны. Учтены темы.','Body text unavailable. Only subjects used.')}</p>`:'')+
        (rows.length?dataTable(cols,rows):noData())+
        `<div class="btn-row" style="margin-top:12px">
          ${cursors.length>1?`<button class="btn sm" id="ixBack">← ${txt('Назад','Back')}</button>`:''}
          ${d.next?`<button class="btn sm" id="ixMore">${companies?txt('Следующие домены','More domains'):txt('Следующие адреса','More addresses')} →</button>`:''}
        </div>`;
      if(d.next)$('#ixMore',pane).onclick=run(()=>{cursors.push(d.next);return search();});
      if(cursors.length>1)$('#ixBack',pane).onclick=run(()=>{cursors.pop();return search();});
      $$('[data-domain]',pane).forEach(btn=>btn.onclick=run(()=>{
        controls.elements.view.value='contacts';controls.elements.domain.value=d.items[btn.dataset.domain].domain;
        cursors.splice(1);return search();
      }));
      $$('[data-client]',pane).forEach(btn=>btn.onclick=run(()=>openProfile(btn.dataset.client,query,search)));
    };
    controls.onsubmit=run(e=>{e.preventDefault();cursors.splice(1);return search();});
    controls.oninput=()=>{generation++;pane.innerHTML='';cursors.splice(1);};
    await search();
  }

  async function openProfile(anchor,query={},onReview){
    const params={days:query.days||30,with_text:query.with_text||false,idle_days:query.idle_days||30};
    const statuses={
      pending:txt('Проверить','Pending'),kept:txt('Выполнено','Kept'),cancelled:txt('Отменено','Cancelled'),
      resolved:txt('Урегулировано','Resolved'),dismissed:txt('Ложное совпадение','False match')};
    const decisions=(m,i)=>Object.entries(m.reviews).map(([signal,review])=>{
      const keys=signal==='promise'?['pending','kept','cancelled','dismissed']:['pending','resolved','dismissed'];
      return `<form class="btn-row" data-review="${i}" data-signal="${signal}">
        <label>${clientLabels[signal]} · ${txt('в этом письме','in this message')}
        <select name="status">${options(keys.map(k=>[k,statuses[k]]),review.status)}</select></label>
        <button class="btn sm">${txt('Сохранить','Save')}</button></form>`;
    }).join('');
    const box=modal(txt('Карточка клиента','Customer profile'),`<div id="ixProfile"></div>
      <label>${txt('История за всё время','Full history')} <select id="ixKind">${clientOptions(['unanswered','complaint','unresolved','delay','leaving','offer','promise','review','evidence'])}</select></label>
      <div id="ixMailHistory"></div>`,{wide:true});
    const pane=$('#ixProfile',box.body), thread=$('#ixMailHistory',box.body), kind=$('#ixKind',box.body);
    let generation=0;
    const loadPage=async(offset=0)=>{
      const rev=++generation;
      thread.innerHTML='<div class="empty"><div class="spinner"></div></div>';
      const d=await api('/insights/clients/'+anchor+'?'+new URLSearchParams({...params,kind:kind.value,offset}));
      if(!pane.isConnected||rev!==generation)return;
      const months=d.activity.map(x=>[esc(x.month),x.incoming,x.outgoing]);
      pane.innerHTML=`<h3 style="overflow-wrap:anywhere">${uesc(d.peer)}</h3>${incomplete(d)}
        <p>${uesc(d.accounts.join(' · '))} · ${date(d.last)}</p>
        <p>${clientSignals(d)}</p><p class="muted small">${txt('С текстом','With body')} ${d.with_body} / ${d.incoming+d.outgoing}</p>
        ${Object.keys(d.repeat_topics).length?`<p>${txt('Повторные темы нерешённых жалоб','Recurring unresolved complaints')} · ${Object.entries(d.repeat_topics).map(([k,v])=>esc(k)+' × '+v).join(', ')}</p>`:''}
        ${d.delay?`<p>${txt('Обстоятельства просрочки','Overdue reply context')} · ${Object.entries(d.delay_reasons).map(([k,v])=>esc(delayLabels[k])+' × '+v).join(', ')}</p>`:''}
        ${d.evidence?`<p class="muted small">${txt('Похожие действия в последующих письмах требуют проверки. Итог подтверждаете вы.','Check related actions in later messages before recording the outcome.')}</p>`:''}
        <details style="margin-bottom:16px"><summary>${txt('Активность по месяцам','Monthly activity')}</summary>
          ${dataTable([txt('Месяц','Month'),txt('Входящие','Received'),txt('Исходящие','Sent')],months)}</details>`;
      thread.innerHTML=(d.messages.map((m,i)=>`<article style="border-top:1px solid var(--border);padding:12px 0;overflow-wrap:anywhere">
        <div class="btn-row"><button class="btn sm" data-original="${i}">${m.dir===1?'↙':'↗'} ${date(m.ts)}</button>
        ${m.card_id?`<button data-thread="${m.card_id}" class="btn sm">#${m.card_id}</button>`:''}
        <span class="muted small">${uesc(m.mailbox)}</span> <strong>${uesc(trunc(m.subject,140))}</strong></div>
        <div class="small">${['complaint','unresolved','leaving','offer','unanswered'].filter(k=>m[k]&&!(k==='complaint'&&m.unresolved)).map(k=>esc(clientLabels[k])).join(' · ')}</div>
        ${m.delay.length?`<p class="small rp-red">${m.delay.map(k=>esc(delayLabels[k])).join(' · ')}</p>`:''}
        ${m.promises.map((p,j)=>`<p class="${p.check?'rp-red':''}">${p.check?'⚑ ':''}${clientLabels.promise} · ${uesc(p.text)}
          ${p.due?' · '+txt('до ','before ')+date(p.due):''} ${evidenceLink(p,i,j)}</p>`).join('')}${decisions(m,i)}</article>`).join('')||noData())+
        `<div class="btn-row">${offset?`<button id="ixEarlier" class="btn sm">← ${txt('Назад','Back')}</button>`:''}
        ${d.matched?`<span>${offset+1}–${offset+d.messages.length} / ${d.matched}</span>`:''}
        ${offset+50<d.matched?`<button id="ixLater" class="btn sm">${txt('Далее','Next')} →</button>`:''}</div>`;
      linkFollowUps(thread,d.messages,box);
      $$('[data-review]',thread).forEach(f=>f.onsubmit=run(async e=>{
        e.preventDefault();
        const m=d.messages[f.dataset.review], signal=f.dataset.signal, review=m.reviews[signal];
        if(f.elements.status.value===review.status)return;
        await api('/insights/reviews/'+m.id,{method:'PATCH',body:{signal,revision:review.revision,
          with_text:d.with_text,status:f.elements.status.value}});
        await loadPage(offset);
        if(onReview)await onReview();
      }));
      $$('[data-original]',thread).forEach(b=>b.onclick=()=>{const m=d.messages[b.dataset.original];box.close();openMailMessage(m.account_id,m.id,m.folder);});
      $$('[data-thread]',thread).forEach(b=>b.onclick=run(()=>{box.close();return openCard(b.dataset.thread);}));
      if(offset)$('#ixEarlier',thread).onclick=run(()=>loadPage(offset-50));
      if(offset+50<d.matched)$('#ixLater',thread).onclick=run(()=>loadPage(offset+50));
      box.body.scrollTop=0;
    };
    kind.onchange=run(()=>loadPage());
    try{await loadPage();}catch(e){box.close();throw e;}
  }

  async function workloadForm(){
    body.innerHTML=`<div class="card"><form id="ixCapacity" class="an-toolbar rp-frow">
      <label>${txt('Порог очереди','Waiting at least')}<input type="number" name="min_open" style="background:var(--bg-elev);color:var(--text);border:1px solid var(--border);border-radius:var(--radius-sm);width:6rem" min="1" max="1000000" value="5" required></label>
      <label>${txt('Просрочено от, %','Overdue at least, %')}<input type="number" name="overdue_pct" style="background:var(--bg-elev);color:var(--text);border:1px solid var(--border);border-radius:var(--radius-sm);width:6rem" min="0" max="100" value="25" required></label>
      <button class="btn primary">${txt('Пересчитать','Recalculate')}</button></form>
      <p class="muted small">${txt('Письма считаются по фактическому ящику сотрудника за период. Очередь включает все обращения, где клиент ждёт ответа сейчас. Флаг перегрузки появляется при достижении обоих порогов.','Messages count by actual staff mailbox in this period. The queue includes all customers still waiting. The flag requires both thresholds.')}</p>
      <div id="ixStaff"></div></div>`;
    const controls=$('#ixCapacity',body), pane=$('#ixStaff',body);
    let generation=0;
    const calculate=async()=>{
      const rev=++generation;
      const params=new URLSearchParams({...scope(),...Object.fromEntries(new FormData(controls))});
      const d=await api('/insights/workload?'+params);
      if(!pane.isConnected||rev!==generation)return;
      function table(items,team){
        if(!items.length)return noData();
        const cols=[team?txt('Отдел','Department'):txt('Сотрудник или ящик','Employee or mailbox'),
          txt('Входящие','Received'),txt('Исходящие','Sent'),txt('Вне графика','Off hours'),txt('Сб и вс','Sat & Sun'),
          txt('Первые ответы','First replies'),txt('В срок','Within SLA'),txt('Среднее','Mean'),txt('Максимум','Max'),
          txt('Ждут','Waiting'),txt('Просрочено','Overdue'),txt('Без владельца от 3 дней','Unassigned for 3+ days')];
        return dataTable(cols,items.map(x=>[(x.overloaded?`<span class="rp-red" title="${txt('Перегрузка','Overload')}">⚑ </span>`:'')+
          uesc(team?x.department:x.name)+(team?'':`<div class="muted small">${uesc(x.department)}</div>`),
          x.incoming,x.outgoing,x.afterhours,x.weekend,x.first_replies,x.on_time,fmtDur(x.mean_response_s),
          fmtDur(x.max_response_s),x.waiting,x.overdue+(x.overdue_pct!=null?' · '+x.overdue_pct+'%':''),x.forgotten]));
      }
      pane.innerHTML=`${incomplete(d)}${staffNote(d)}<h3>${txt('Отделы','Departments')} · ${txt('Перегрузка','Overload')} ${d.departments.filter(x=>x.overloaded).length} / ${d.departments.length}</h3>
        ${table(d.departments,true)}<h3 style="margin-top:18px">${txt('Сотрудники','Employees')}</h3>${table(d.staff,false)}
        <h3 style="margin-top:18px">${txt('Первый ответ из другого отдела','First replies across departments')}</h3>
        <p class="muted small">${txt('Отбор по ящику и отделу первого ответа. Смена подразделения у одного ящика тоже учитывается.','Filters apply to the responding mailbox and department. A mailbox changing departments is also counted.')}</p>
        ${d.cross_team.length?dataTable([txt('Открыли','Opened by'),txt('Ответили','Responded by'),txt('Первые ответы','First replies'),
          txt('В срок','Within SLA'),txt('Среднее','Mean')],d.cross_team.map(x=>[uesc(x.source),uesc(x.target),x.count,x.on_time,fmtDur(x.mean_response_s)])):noData()}
        <h3 style="margin-top:18px">${txt('Передачи между ответственными','Transfers between owners')} · ${d.transfer_count}</h3>
        ${d.transfers.length?dataTable([txt('От кого','From'),txt('Кому','To'),txt('Передачи','Transfers')],d.transfers.map(x=>[uesc(x.source),uesc(x.target),x.count])):noData()}`;
    };
    controls.onsubmit=run(e=>{e.preventDefault();return calculate();});
    await calculate();
  }

  function analysisForm(){
    body.innerHTML=`<div class="card"><form class="an-toolbar" id="ixText">
      <input name="query" type="text" style="flex:1" maxlength="500" placeholder="${txt('Поиск по смыслу или всем темам','Search by meaning or leave empty')}">
      <select name="only">${options([['',txt('Все письма','All messages')],['urgent',txt('Срочные','Urgent')],['negative',txt('Недовольство','Negative feedback')],['lost',txt('Риск потери заявки','At risk')],['promise',txt('Обещания','Commitments')],['check',txt('Проверьте срок обещания','Check missed deadlines')],['unresolved',txt('Проблема осталась','Still unresolved')],['leaving',clientLabels.leaving],['evidence',clientLabels.evidence]])}</select>
      <label><input type="checkbox" name="full_history"> ${txt('Весь выбранный период','Entire selected period')}</label>
      <button class="btn primary">${txt('Проанализировать','Analyze')}</button></form>
      <p class="muted small">${esc(meta.model)} · ${txt('Локально, без отправки текстов наружу. Обычно берём 300 последних писем. Проверка всего периода может занять больше времени. Сверяйте подсказки с оригиналом.','Processed locally, by default on 300 recent messages. A full period scan may take longer. Check suggestions against the source.')}</p>
      <div id="ixResults" style="margin-top:16px"></div></div>`;
    $('#ixText',body).onsubmit=run(async e=>{
      e.preventDefault(); const control=e.currentTarget, result=$('#ixResults',body), button=$('button',control);
      const data=Object.fromEntries(new FormData(control)), fields=scope();
      button.disabled=true;
      try{
        const r=await api('/insights/analysis',{method:'POST',body:{...data,full_history:control.elements.full_history.checked,department:fields.department,account_id:fields.account_id,days:fields.days}});
        const tone={mixed:txt('Смешанная','Mixed'),positive:txt('Положительная','Positive'),negative:txt('Негативная','Negative')};
        const confidence={unknown:'—',medium:txt('Средняя','Medium'),low:txt('Низкая','Low')};
        result.innerHTML=`<div class="muted small">${txt('Писем с текстом','With body text')} ${r.with_body} / ${r.examined}
          · ${txt('Показано','Shown')} ${r.items.length} / ${r.matched}${r.method==='rules'?'':' · '+esc(r.method)}
          ${r.truncated?' · '+txt('Выборка ограничена','Sample limited'):''}</div>
          <p>${Object.entries(r.topics).map(([topic,v])=>esc(topic)+' · '+v).join('  /  ')}</p>
          ${r.items.map((x,i)=>`<article style="padding:14px 0;border-top:1px solid var(--border)">
            <div class="btn-row"><button class="btn sm" data-source="${i}">↗ ${date(x.ts)}</button><button data-case="${x.card_id}" class="btn ghost sm">#${x.card_id}</button>
            <b>${uesc(trunc(x.subject,120))}</b></div>
            <p class="small">${[x.topic||txt('Тема не определена','No topic'),txt('Уверенность','Confidence')+' · '+confidence[x.confidence],tone[x.tone],x.unresolved?txt('Проблема осталась','Still unresolved'):'',x.leaving?clientLabels.leaving:'',x.urgent?txt('Срочно','Urgent'):'',x.lost?txt('Нет владельца и ответа три дня','Unassigned for 3+ days'):'',x.similarity!=null?txt('Сходство','Similarity')+' '+x.similarity:''].filter(Boolean).map(esc).join(' · ')}</p>
            <p>${uesc(x.summary)}</p><div class="muted small">${uesc([...x.amounts,...x.dates,...x.details].join(' · '))}</div>
            ${x.promises.map((p,j)=>`<p class="${p.check?'rp-red':''}">${p.check?'⚑ '+txt('Проверить','Review'):txt('Обещание','Commitment')} · ${uesc(p.text)} ${evidenceLink(p,i,j)}</p>`).join('')}
          </article>`).join('')}`;
        linkFollowUps(result,r.items);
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
        <label>${txt('Состояние','Status as of')} <select name="cutoff">
          ${options([['now',txt('Сейчас','Now')],['each',txt('На конец каждого периода','At each period end')],
            ['date',txt('На дату','At a date')]])}</select></label>
        <label id="ixAsOf" hidden>${txt('На конец дня','End of day')} · ${esc(meta.timezone)} <input type="date" name="as_of" disabled></label>
      </div><div class="an-toolbar">
        <label><input name="mask" type="checkbox"> ${txt('Скрыть имена, адреса и отделы','Mask names, addresses and departments')}</label>
        <label>${txt('Водяной знак','Watermark')} <input type="text" name="watermark" maxlength="80" autocomplete="off"></label>
        <button class="btn primary">${txt('Построить','Run report')}</button>
      </div><details><summary>${txt('Показатели отчёта','Report metrics')}</summary>
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:8px;padding:16px 0">
      ${Object.entries(meta.metrics).map(([k,v])=>`<label><input type="checkbox" name="metrics" value="${k}" ${meta.defaults.includes(k)?'checked':''}> ${esc(label(k,v))}</label>`).join('')}</div></details>
      <details id="ixFormula"><summary>${txt('Формула KPI','KPI formula')}</summary>
        <p class="muted small">${txt('Значение считается отдельно для каждой группы и для общего итога. Доступны все показатели, даже скрытые в таблице. Деление на ноль или пропуск данных дают прочерк.','Each group and total is calculated separately. Any metric can be used, even when hidden in the table. A dash means missing data or division by zero.')}</p>
        <div class="an-toolbar"><label>${txt('Добавить показатель','Insert metric')}
          <select id="ixInsert">${options([['',txt('Выберите показатель','Select metric')],...Object.entries(meta.metrics).map(([k,v])=>[k,label(k,v)+' · '+k])])}</select></label>
          <label style="flex:1">KPI<input style="min-width:180px;width:100%;font-family:monospace" name="formula" type="text" maxlength="256" spellcheck="false" autocomplete="off" placeholder="100 * resolved / total"></label>
        </div>
        <div class="btn-row">${['+','-','*','/','(',')'].map(op=>`<button class="btn sm" type="button" data-op="${op}">${op}</button>`).join('')}
          <button class="btn sm" type="button" data-example="100 * resolved / total">${txt('Доля решённых, %','Resolved, %')}</button>
          <button class="btn sm" type="button" data-example="mean_response_s / 60">${txt('Среднее до ответа, мин','Mean response, min')}</button>
          <button class="btn sm" type="button" data-example="">${txt('Очистить','Clear')}</button></div>
      </details></form>
      <div id="ixReport" style="margin-top:14px"></div></div><div id="ixSchedules" class="card" style="margin-top:14px"></div>`;
    const builder=$('#ixBuilder',body), panel=$('#ixReport',body), schedules=$('#ixSchedules',body);
    const formula=builder.elements.formula, insert=$('#ixInsert',builder);
    const appendTerm=term=>{
      const {selectionStart:start,selectionEnd:end}=formula;
      if(formula.value.length+term.length-(end-start)>formula.maxLength)return;
      formula.setRangeText(term,start,end,'end');formula.focus();
      formula.dispatchEvent(new Event('input',{bubbles:true}));
    };
    insert.onchange=()=>{if(insert.value)appendTerm(insert.value);insert.value='';};
    $$('[data-op]',builder).forEach(b=>b.onclick=()=>appendTerm(b.dataset.op));
    $$('[data-example]',builder).forEach(b=>b.onclick=()=>{formula.select();appendTerm(b.dataset.example);});
    let generation=0;
    const build=async()=>{
      const rev=++generation;
      const fd=new FormData(builder);
      const selected=fd.getAll('metrics');
      if(!selected.length){toast(txt('Выберите показатели','Select metrics'),'','warn');return;}
      const fields=scope(), days=Number(fields.days), group_by=fd.get('group_by');
      delete fields.days;
      if(fields.account_id)fields.account_id=Number(fields.account_id);
      const filters={...fields,group_by,metrics:selected,formula:formula.value.trim(),mask:fd.has('mask'),watermark:fd.get('watermark'),period_end:fd.get('cutoff')==='each'};
      const params=new URLSearchParams({...filters,days,metrics:selected.join(','),date_from:fd.get('date_from'),date_to:fd.get('date_to'),as_of:fd.get('as_of')||''});
      const url='/insights/report?'+params, d=await api(url);
      if(rev!==generation || !panel.isConnected)return;
      const metrics=d.columns.slice(1).map(col=>col.key);
      const val=(row,key)=>row?.[key]==null?'—':Number(row[key]).toLocaleString(UI_LOCALE,{maximumFractionDigits:key==='kpi'?4:1});
      const total=txt('Всего','Total'), calendar=['day','month'].includes(group_by);
      const current=new Set(d.rows.map(row=>row.group));
      const rows=[...d.rows,...d.previous_rows.filter(x=>!current.has(x.group)).map(x=>({group:x.group}))];
      const periodTable=(items,summary,compare=false)=>{
        const data=[...items,{group:total,...summary}];
        const header=d.columns.map((col,i)=>`<th>${esc(label(i?col.key:group_by,col.title))}</th>`).join('');
        const lines=data.map((row,i)=>{
          const prev=i===items.length?d.previous:previous.get(row.group);
          const cells=metrics.map(k=>`<td>${val(row,k)}${compare?`<div class="muted small">${val(prev,k)}</div>`:''}</td>`).join('');
          return `<tr><th style="text-transform:none;letter-spacing:normal;min-width:125px;max-width:280px;overflow-wrap:anywhere">${uesc(row.group)}</th>${cells}</tr>`;
        }).join('');
        return `<div class="table-wrap an-card"><table class="tbl"><thead><tr>${header}</tr></thead><tbody>${lines}</tbody></table></div>`;
      };
      const previous=new Map(d.previous_rows.map(x=>[x.group,x]));
      const changes=['kpi','sla_pct','fcr_pct','reopen_pct','overdue_pct','first_response_s','resolution_s'].filter(k=>metrics.includes(k));
      const indicator=k=>{
        const a=d.summary[k], b=d.previous[k], pct=k.endsWith('_pct');
        if(k==='kpi')return `<div class="kpi"><span class="k-label">KPI</span>
          <span class="k-value">${val(d.summary,k)}</span><span class="k-sub">${txt('Ранее','Previous')} · ${val(d.previous,k)}</span></div>`;
        const delta=a==null||b==null?null:Math.round((a-b)*10)/10;
        const change=delta==null?'—':(delta>0?'+':delta<0?'−':'')+
          (pct?fmtNum(Math.abs(delta))+txt(' п. п.',' pp'):fmtDur(Math.abs(delta)));
        const value=a==null?'—':(pct?fmtNum(a)+'%':fmtDur(a));
        return `<div class="kpi"><span class="k-label">${esc(label(k,meta.metrics[k]))}</span>
          <span class="k-value">${esc(value)}</span><span class="k-sub">Δ ${esc(change)}</span></div>`;
      };
      panel.innerHTML=`<div class="an-toolbar">
        ${['xlsx','pdf','csv'].map(fmt=>`<a class="btn sm" href="/api${esc(url)}&amp;format=${fmt}" download>↓ ${fmt.toUpperCase()}</a>`).join('')}
        ${fd.get('as_of')?`<span class="small">${txt('Рассылка доступна для подвижного периода.','Scheduling requires a rolling period.')}</span>`:
          `<button class="btn sm" id="ixSchedule">${txt('Настроить рассылку','Schedule report')}</button>`}
        <span class="small muted">${date(d.since)} — ${date(d.until)} · ${d.complete?'':txt('Данные неполные','Incomplete data')}</span></div>
        <p class="small muted">${txt('Срез на','As of')} ${date(d.as_of)}${d.period_end?' / '+date(d.previous_as_of):''}
          ${d.mask?' · '+txt('Группы обезличены','Groups masked'):''} ${uesc(d.watermark,'')}</p>
        ${staffNote(d)}<div class="an-kpis">${changes.map(indicator).join('')}</div>
        <select id="ixMetric" style="max-width:100%">${options(metrics.map(k=>[k,k==='kpi'?'KPI':label(k,meta.metrics[k])]))}</select>
        <div id="ixBars" class="an-chart" style="margin:12px 0"></div>
        ${calendar?`<h3>${txt('Выбранный период','Selected period')}</h3>${periodTable(d.rows,d.summary)}
          <h3>${txt('Предыдущий период','Previous period')}</h3>${periodTable(d.previous_rows,d.previous)}`:
          `<p class="muted small">${txt('По дате открытия обращения. Второе число в строке относится к предыдущему периоду той же длины.','Grouped by opening date. Second values refer to the preceding period of equal duration.')}</p>
          ${periodTable(rows,d.summary,true)}`}
        <p class="small muted">SLA · ${d.summary.on_time} / ${d.summary.sla_total} · ${txt('Расчёт','Calculated')} ${date(d.generated_at)}</p>`;
      const pick=$('#ixMetric',panel);
      const draw=()=>{
        const plot=$('#ixBars',panel);
        if(!plot?.isConnected)return;
        const k=pick.value;
        if(k==='kpi'&&d.rows.some(row=>row.kpi<0)){
          plot.innerHTML=`<span class="muted small">${txt('Отрицательные значения KPI доступны в таблице.','Negative KPI values are shown in the table.')}</span>`;return;
        }
        if(calendar){
          const unit=k.endsWith('_pct')?'%':'';
          chartMulti(plot,d.rows.map(row=>row.group),[{name:k==='kpi'?'KPI':label(k,meta.metrics[k]),color:CHART_COLORS[0],
            values:d.rows.map(row=>row[k])}],{raw:true,height:210,max:unit?100:undefined,yfmt:v=>fmtNum(Math.round(v*10)/10)+unit});
        }else{
          const present=d.rows.filter(row=>row[k]!=null).slice(0,20);
          chartHBars(plot,present.map(row=>({label:row.group,value:row[k]})),
            {raw:true,height:Math.max(80,present.length*27+14),labelChars:28});
        }
      };
      pick.onchange=draw; draw(); registerCharts([draw]);
      if(!fd.get('as_of'))$('#ixSchedule',panel).onclick=()=>scheduleForm(filters,days);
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
        <p class="muted small">${txt('Используются фильтры последнего отчёта. Проверьте получателей перед включением.','Uses the latest report filters. Review recipients before enabling.')}
        ${filters.mask?txt('Группы обезличены.','Groups masked.'):txt('Группы показаны открыто.','Group names visible.')} ${uesc(filters.watermark,'')} ${filters.formula?'KPI · '+esc(filters.formula):''}</p>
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
    builder.oninput=()=>{
      generation++;panel.innerHTML='';
      const choose=builder.elements.cutoff.value==='date';
      $('#ixAsOf',builder).hidden=builder.elements.as_of.disabled=!choose;
      builder.elements.as_of.required=choose;
    };
    builder.onsubmit=run(async e=>{e.preventDefault();await build();});
    await Promise.all([build(),listSchedules()]);
  }
  await load();
}
