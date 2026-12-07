/* NDIM workflow: the journey as guided steps, from evidence to counter-narratives and a repeatable report.
   Uses chat.js helpers ($, el, icon, api, apiBase, headers, markdown, state). Every computing step calls the same
   engine routes as the chat's journey card; decisions stay on buttons only the researcher presses. */
(function(){
const W = {journey:null, list:[], step:'setup', busy:false, samples:null, draft:{encoder:'keyword', topic:'clean_cooking'}, sandbox:null, codes:{}, coder:''};
const ws = () => state.workspace || 'ndim-core';
const J = (id='') => `/engine/workspaces/${encodeURIComponent(ws())}/journeys${id?'/'+id:''}`;
const post = (url, body) => api(url, {method:'POST', body:JSON.stringify(body||{})});

const ENCODERS = [
  {id:'keyword', name:'Automatic · keyword reader', short:'Automatic', text:'Offline. Counts trust, barrier and rumour words from fixed lists. Fast and exactly repeatable, but it reads words, not meaning.'},
  {id:'claude', name:'AI · Claude reads the notes', short:'AI', text:'Claude scores each note and quotes the words it relied on; keyword scores are shown beside it. Only research-use or synthetic notes without personal data are sent.'},
  {id:'human', name:'Human · you score each note', short:'Human', text:'You (or your team) give each accepted note a trust and a barrier score and its themes. The models use your scores; the keyword scores are shown for comparison.'},
  {id:'human_ai', name:'Human + AI · both, compared', short:'Human + AI', text:'You score each note and Claude reads it too. The models use the average, and NDIM reports how far apart you and the AI were.'},
];
const STEPS = [
  {id:'setup', title:'Question & setup', icon:'pencil',
   what:'Gives the analysis a project title, states what you want to learn, and fixes, before you see any results, which topic word lists apply and who reads the notes.',
   decide:'The project title, the research question, the topic, and who scores the notes: automatic, AI, human, or human and AI together.',
   read:'Nothing is computed yet. Choosing the reader now, not after seeing scores, keeps the analysis honest.'},
  {id:'evidence', title:'Add evidence', icon:'clip',
   what:'Collects field notes: pasted text, a sample dataset, or an interview recording turned into a draft transcript you correct. Every note carries its place, source, period, language and permission.',
   decide:'What goes in, and the permission for each note (research use confirmed, synthetic, or not yet confirmed).',
   read:'Each note is checked automatically as it arrives (next step). Recordings are never stored: only the corrected text is kept.'},
  {id:'review', title:'Check & decide', icon:'check',
   what:'The gate checks each note for missing details, personal data (names, phone numbers, ID numbers), sensitive topics and instruction-like text. You then accept or reject each note.',
   decide:'Accept or reject every note. A flagged note can only be accepted with a written reason.',
   read:'Only accepted notes reach any model. Green = eligible, amber = look before accepting, red = blocked.'},
  {id:'encoding', title:'Encode the notes', icon:'spark',
   what:'Turns each accepted note into numbers the models can use: trust (0–1), adoption barrier (0–1), themes and misinformation risk.',
   decide:'With Human coding: your scores for every note. Otherwise just run it.',
   read:'Trust near 0.5 and barrier near 0.33 mean the note says little either way. Scores are interpretations, not measurements; compare readers where you have them.'},
  {id:'model', title:'Model & digital twin', icon:'flask',
   what:'Runs the population model (who moves from unaware to adopting over time) and the household network model, then the digital twin, which re-runs the model with what you observed in the field, then the Bayesian update and the action ranking.',
   decide:'Your field observations for the twin: the adoption you observed and any shift in trust or barrier you saw. There are no defaults.',
   read:'Curves are illustrative scenarios in model days, not forecasts. The constants are hand-set until calibrated to real adoption data.'},
  {id:'sandbox', title:'Sandbox: what if?', icon:'resume',
   what:'Asks a counterfactual: what might this study have looked like if participants had NOT received stoves? The model is re-run with eight named assumptions and the rumours own use would have answered are ranked first.',
   decide:'Nothing to approve: it is a hypothetical. You can re-run it as often as you like.',
   read:'The difference between the two curves is the stoves\' illustrative effect under those assumptions. Nothing here is written into the journey or its report.'},
  {id:'counter', title:'Counter-narratives', icon:'book',
   what:'Builds the knowledge graph (places, themes, signals) and the inoculation lab: pre-bunking messages, refutations and short counter-messages drafted from the diagnosis of each rumour.',
   decide:'Which drafts are worth testing. Every draft needs human review and editing before any use; NDIM never posts anything.',
   read:'A pre-bunk warns before a rumour arrives; a refutation answers it after; counter-messages must be truthful and cite evidence.'},
  {id:'narratives', title:'Narratives & clusters', icon:'list',
   what:'Shows the narratives people tell (from a narrative coding of every answer), the groups of people who tell the same narratives, three graphs, and the narrative sandbox: counter-narratives drafted from participants\' own words and tested per site in the twin.',
   decide:'Upload the narrative coding (from your coders, or Claude working from the codebook), how many groups to look at, and which counter-narratives deserve a test with people.',
   read:'Groups are of people, not words. Below 0.7 stability call them tendencies, not groups. Campaign effects are assumptions, adoption figures are simulated, trust and barrier come from the coding.'},
  {id:'report', title:'Report & repeat', icon:'down',
   what:'Assembles the evidence grade, model summary and full audit trail into a policy draft, and saves a recipe: everything needed for someone else to repeat this analysis and check they get the same numbers.',
   decide:'Approve the policy draft export in your own words.',
   read:'Automatic and human journeys repeat exactly. With AI reading, scores repeat approximately (about ±0.1), so the repeat shows what changed.'},
];
const STAGE_OF = {narratives:[], setup:[], evidence:['intake','gate'], review:['repository'], encoding:['encoding'], model:['compartmental','agents','digital','bayes','rl'], sandbox:[], counter:['graph','inoculation'], report:['policy']};

function done(id){return W.journey?.stages?.find(s=>s.id===id)?.status==='done';}
function stepState(step){
  const j=W.journey; if(!j)return step.id==='setup'?'current':'locked';
  const ids=STAGE_OF[step.id];
  if(step.id==='setup')return 'done';
  if(step.id==='sandbox')return W.sandbox?'done':done('encoding')?'ready':'locked';
  if(step.id==='narratives')return W.narr?.journey===j.journey_id&&W.narr.coding?'done':done('encoding')?'ready':'locked';
  if(step.id==='review')return j.records.length&&j.records.every(r=>r.review)?'done':j.records.length?'ready':'locked';
  if(step.id==='evidence')return j.records.length?'done':'ready';
  if(ids.every(done))return 'done';
  if(step.id==='encoding')return j.records.some(r=>r.review?.decision==='accept')?'ready':'locked';
  if(step.id==='model'||step.id==='counter')return done('encoding')?'ready':'locked';
  if(step.id==='report')return ['digital','bayes','rl','graph','inoculation'].every(done)?'ready':'locked';
  return 'locked';
}

// ---------- shell ----------
function show(on){
  document.body.dataset.view=on?'workflow':'chat';
  $('view-chat').classList.toggle('on',!on);$('view-workflow').classList.toggle('on',on);
  if(on)open();
}
async function open(){
  try{W.list=(await api(J())).journeys||[];}catch(err){W.list=[];W.error=err.message;}
  render();
}
async function load(id){
  W.journey=await api(J(id)+'?full=true');W.sandbox=null;W.codes={};
  W.step=(STEPS.find(s=>['ready','current'].includes(stepState(s)))||STEPS[STEPS.length-1]).id;
  render();
}
async function refresh(){W.journey=await api(J(W.journey.journey_id)+'?full=true');render();}
async function act(fn,okMsg){
  if(W.busy)return;W.busy=true;W.note='';render();
  try{await fn();if(okMsg)W.note=okMsg;W.error='';}catch(err){W.error=err.message;}
  W.busy=false;render();
}

// In-form actions (draft a transcript or translation) must not redraw the page, or what was typed is lost.
async function local(statusEl,fn,okMsg){
  statusEl.className='wf-status';statusEl.textContent='Working…';
  try{await fn();statusEl.textContent=okMsg||'Done.';statusEl.classList.add('ok');}catch(err){statusEl.textContent=err.message;statusEl.classList.add('bad');}
}
function render(){
  const root=$('workflow');root.replaceChildren();
  const head=el('div',{class:'wf-head'},
    el('div',{},el('div',{class:'wf-kicker',text:'NDIM WORKFLOW'}),el('h1',{text:W.journey?(W.journey.title||W.journey.question):'Evidence to counter-narratives, step by step'}),W.journey?.title?el('p',{class:'wf-question',text:W.journey.question}):null),
    el('div',{class:'wf-head-actions'},
      el('select',{'aria-label':'Open an analysis',onchange:e=>{if(e.target.value==='new'){W.journey=null;W.step='setup';render();}else if(e.target.value)load(e.target.value);}},
        el('option',{value:'',text:W.list.length?`Open an analysis (${W.list.length})`:'No saved analyses yet'}),
        el('option',{value:'new',text:'＋ New analysis'}),
        ...W.list.map(j=>el('option',{value:j.journey_id,text:`${(j.title||j.question).slice(0,60)} · ${j.stages_done} steps`}))),
      el('label',{class:'btn ghost wf-upload'},icon('resume'),'Repeat from a recipe',el('input',{type:'file',accept:'.json,application/json',hidden:'',onchange:e=>replayFile(e.target.files[0])}))));
  const rail=el('ol',{class:'wf-rail'},...STEPS.map((s,i)=>{const st=stepState(s);
    return el('li',{class:`wf-stop ${st} ${W.step===s.id?'active':''}`},el('button',{type:'button',disabled:st==='locked'?'':undefined,onclick:()=>{W.step=s.id;render();}},
      el('span',{class:'wf-num'},st==='done'?icon('check'):String(i+1)),el('span',{class:'wf-stop-text'},el('b',{text:s.title}),el('small',{text:st==='done'?'Done':st==='locked'?'Waiting for an earlier step':'Ready'}))));}));
  const step=STEPS.find(s=>s.id===W.step);
  const body=el('section',{class:'wf-body'},
    el('div',{class:'wf-step-title'},el('span',{class:'wf-step-icon'},icon(step.icon)),el('div',{},el('div',{class:'wf-kicker',text:`STEP ${STEPS.indexOf(step)+1} OF ${STEPS.length}`}),el('h2',{text:step.title}))),
    explainer(step),
    W.error?el('div',{class:'callout error'},icon('alert'),el('span',{text:W.error})):null,
    W.note?el('div',{class:'callout ok'},icon('check'),el('span',{text:W.note})):null,
    el('div',{class:'wf-panel'},...(()=>{try{return PANELS[step.id]()||[];}catch(err){console.error(err);return [el('div',{class:'callout error'},icon('alert'),el('span',{text:'This step could not be shown: '+err.message}))];}})()),
    nav(step));
  root.append(head,el('div',{class:'wf-grid'},rail,body));
  if(W.busy)root.append(el('div',{class:'wf-busy'},icon('spin','spin'),'Working…'));
}
function explainer(step){
  return el('details',{class:'wf-explain',open:''},el('summary',{},icon('cap'),'What this step does'),
    el('dl',{},el('dt',{text:'What happens'}),el('dd',{text:step.what}),el('dt',{text:'What you decide'}),el('dd',{text:step.decide}),el('dt',{text:'How to read it'}),el('dd',{text:step.read})));
}
function nav(step){
  const i=STEPS.indexOf(step),next=STEPS[i+1],prev=STEPS[i-1];
  return el('div',{class:'wf-nav'},prev?el('button',{type:'button',class:'btn ghost',onclick:()=>{W.step=prev.id;render();}},icon('back'),prev.title):el('span'),
    next?el('button',{type:'button',class:'btn primary',disabled:stepState(next)==='locked'?'':undefined,onclick:()=>{W.step=next.id;W.note='';render();}},'Next: '+next.title):el('span'));
}
const story=(stage)=>{const p=W.journey?.presentation?.stages?.[stage];if(!p)return null;
  return el('div',{class:'wf-story'},p.explanation?el('div',{class:'md',html:markdown(p.explanation)}):null,
    ...(p.sentences||[]).map(s=>el('p',{text:s})),p.limits?el('p',{class:'wf-limits',text:'Limits: '+(Array.isArray(p.limits)?p.limits.join(' '):p.limits)}):null);};
const details=(obj,label='Details (numbers)')=>obj?el('details',{class:'wf-details'},el('summary',{text:label}),el('pre',{text:JSON.stringify(obj,null,1).slice(0,20000)})):null;
const runBtn=(label,fn,primary=true)=>el('button',{type:'button',class:'btn '+(primary?'primary':''),disabled:W.busy?'':undefined,onclick:fn},icon('play'),label);
const stage=(id,body={})=>act(async()=>{await post(J(W.journey.journey_id)+'/stages/'+id,body);await refresh();});
const out=(id)=>W.journey?.outputs?.[id];
const pct=v=>typeof v==='number'?Math.round(v*100)+'%':'—';
function curve(traj,color='var(--accent)'){
  if(!traj?.length)return null;const w=520,h=120,max=traj.length-1;
  const pts=traj.map((p,i)=>`${(i/max*w).toFixed(1)},${(h-(p.adoption||0)*h).toFixed(1)}`).join(' ');
  const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');svg.setAttribute('viewBox',`0 0 ${w} ${h}`);svg.setAttribute('class','wf-curve');svg.setAttribute('preserveAspectRatio','none');
  svg.innerHTML=`<polyline points="${pts}" fill="none" stroke="${color}" stroke-width="2.5"/>`;return svg;
}

// ---------- step panels ----------
const PANELS={
  setup(){
    if(W.journey&&W.editSetup)return setupEditor();
    if(W.journey){const e=ENCODERS.find(x=>x.id===W.journey.encoder)||ENCODERS[0];
      return [frozenNote(),el('div',{class:'wf-actions'},el('button',{type:'button',class:'btn',onclick:()=>{W.editSetup=true;render();}},icon('pencil'),done('encoding')?'Edit the title':'Edit the setup')),el('div',{class:'wf-facts'},fact('Project title',W.journey.title||'—'),fact('Question',W.journey.question),fact('Country',W.journey.country),fact('Topic',W.journey.topic.replace(/_/g,' ')),fact('Who reads the notes',e.name))];}
    const title=el('input',{placeholder:'Example: Cookstoves · Kicukiro · Dec 2026',maxlength:120});
    const q=el('textarea',{rows:2,placeholder:'Example: What makes households in Kicukiro trust or doubt improved cookstoves?',maxlength:1000});
    const topic=el('select',{},...[['clean_cooking','Clean cooking'],['vaccines','Vaccines'],['ai_education','AI in the classroom'],['just_transition','Just transition']].map(([v,t])=>el('option',{value:v,text:t})));
    topic.value=W.draft.topic;topic.onchange=()=>W.draft.topic=topic.value;
    const country=el('input',{value:'Rwanda',maxlength:80});
    const cards=el('div',{class:'wf-choices'},...ENCODERS.map(e=>el('label',{class:'wf-choice'+(W.draft.encoder===e.id?' on':'')},
      el('input',{type:'radio',name:'encoder',value:e.id,checked:W.draft.encoder===e.id?'':undefined,onchange:()=>{W.draft.encoder=e.id;render();}}),
      el('b',{text:e.name}),el('small',{text:e.text}))));
    return [field('Project title',title),field('Research question: what do you want to learn?',q),el('div',{class:'wf-row'},field('Topic (word lists)',topic),field('Country',country)),
      el('div',{class:'wf-label',text:'Who reads the notes (fixed for this analysis)'}),cards,
      el('div',{class:'wf-actions'},runBtn('Start the analysis',()=>act(async()=>{
        if(title.value.trim().length<2)throw Error('Give the analysis a project title.');
        if(q.value.trim().length<8)throw Error('Write a research question of at least 8 characters.');
        const j=await post(J(),{title:title.value.trim(),question:q.value.trim(),country:country.value.trim()||'Rwanda',topic:W.draft.topic,encoder:W.draft.encoder});
        await load(j.journey_id);W.step='evidence';W.list=(await api(J())).journeys||[];},'Analysis started. Add your evidence next.')))];
  },
  evidence(){
    const j=W.journey;const locked=done('encoding');const list=el('div',{class:'wf-notes'},...j.records.map(r=>W.editing===r.record_id?noteEditor(r):noteRow(r,!locked)));
    return [frozenNote(),el('div',{class:'wf-sub',text:`${j.records.length} note(s) in this analysis`}),list,
      locked?null:el('div',{class:'wf-add'},
        el('p',{class:'wf-tip',text:'Tip: bring notes in 10 at a time. Check and decide each batch (next step) before adding the next, so problems are caught early and Claude reads small batches.'}),
        addCsv(),addTranscript(),addSample(),addRecording())];
  },
  review(){
    const j=W.journey;if(!j.records.length)return [el('p',{class:'muted',text:'Add evidence first.'})];
    const frozen=done('encoding');const dec={};const reasons={};const fz=frozenNote();
    const rows=j.records.map(r=>{const g=r.gate||{};const flags=[...(g.pii_flags||[]),...(g.sensitive_flags||[]),...(g.injection_flags||[])];
      const choice=el('select',{disabled:frozen?'':undefined},el('option',{value:'',text:'Decide…'}),el('option',{value:'accept',text:'Accept'}),el('option',{value:'reject',text:'Reject'}));
      choice.value=r.review?.decision||(g.gate==='eligible'?'accept':'');dec[r.record_id]=choice;
      const reason=el('input',{placeholder:flags.length?'Reason for accepting a flagged note (required)':'Reason (optional)',value:r.review?.reason||'',disabled:frozen?'':undefined});reasons[r.record_id]=reason;
      return el('div',{class:'wf-review-row'},el('span',{class:'wf-gate '+(g.gate||'')},g.gate==='eligible'?'Eligible':g.gate==='blocked'?'Blocked':'Look first'),
        el('div',{class:'wf-review-text'},el('b',{text:`${r.admin_unit} · ${r.source_name} · ${r.period}`}),el('p',{text:r.excerpt+(r.excerpt.length>=160?'…':'')}),
          flags.length?el('small',{class:'warn',text:'Flags: '+flags.join(', ')}):null,(g.blockers||[]).length?el('small',{class:'bad',text:'Blocked: '+g.blockers.join('; ')}):null),
        el('div',{class:'wf-review-decide'},choice,reason));});
    const approval=el('input',{placeholder:'Your approval in your own words, e.g. "I reviewed each note and accept these."'});
    return [fz,...rows,frozen?null:el('div',{class:'wf-actions'},approval,
      runBtn('Save my decisions',()=>act(async()=>{
        const decisions=Object.entries(dec).filter(([,c])=>c.value).map(([id,c])=>({record_id:id,decision:c.value,reason:reasons[id].value.trim()||null}));
        if(!decisions.length)throw Error('Choose accept or reject for at least one note.');
        if(approval.value.trim().length<2)throw Error('Write your approval statement.');
        await post(J(j.journey_id)+'/review',{decisions,approval_statement:approval.value.trim()});await refresh();},'Decisions saved. Only accepted notes go on to encoding.')))];
  },
  encoding(){
    const j=W.journey;const enc=out('encoding');const e=ENCODERS.find(x=>x.id===j.encoder);
    const parts=[el('div',{class:'wf-facts'},fact('Reader',e.name),fact('Accepted notes',String(j.records.filter(r=>r.review?.decision==='accept').length)))];
    if(!enc&&['human','human_ai'].includes(j.encoder))parts.push(...humanForm());
    if(!enc)parts.push(el('div',{class:'wf-actions'},runBtn('Run encoding',()=>stage('encoding'))));
    if(enc){
      parts.push(el('div',{class:'wf-facts'},fact('Mean trust',enc.mean.trust?.toFixed(2)),fact('Mean barrier',enc.mean.barrier?.toFixed(2)),fact('Top themes',(enc.themes||[]).map(t=>(typeof t==='string'?t:t[0]).replace(/_/g,' ')).join(', ')||'—')),
        el('p',{class:'muted',text:enc.method}),compareTable(enc),story('encoding'),details(enc));
    }
    return parts;
  },
  model(){
    const parts=[];
    const c=out('compartmental'),a=out('agents');
    parts.push(el('div',{class:'wf-substep'},el('h3',{text:'1 · Population and household models'}),
      c?el('div',{},el('div',{class:'wf-facts'},fact('Population model, final adoption',pct(c.trajectory?.at(-1)?.adoption)),a?fact('Household network, final adoption',pct(a.trajectory?.at(-1)?.adoption)):null),curve(c.trajectory),story('compartmental'),a?story('agents'):null)
       :el('div',{class:'wf-actions'},runBtn('Run both models',()=>act(async()=>{await post(J(W.journey.journey_id)+'/stages/compartmental',{});await post(J(W.journey.journey_id)+'/stages/agents',{});await refresh();})))));
    if(c&&!a)parts.push(el('div',{class:'wf-actions'},runBtn('Run the household model',()=>stage('agents'))));
    const d=out('digital');
    if(c){const obs=el('input',{type:'number',min:0,max:1,step:0.01,placeholder:'e.g. 0.35'}),ts=el('input',{type:'number',min:-1,max:1,step:0.01,value:'0'}),bs=el('input',{type:'number',min:-1,max:1,step:0.01,value:'0'}),ap=el('input',{placeholder:'e.g. "These are the adoption figures from our March visit."'});
      parts.push(el('div',{class:'wf-substep'},el('h3',{text:'2 · Digital twin: your field observations'}),
        d?el('div',{},el('div',{class:'wf-facts'},fact('Observed adoption',pct(d.feedback?.observed_adoption)),fact('Twin, final adoption',pct(d.trajectory?.at(-1)?.adoption))),curve(d.trajectory,'var(--ok)'),story('digital'))
         :el('div',{},el('div',{class:'wf-row'},field('Observed adoption (0–1)',obs),field('Trust shift you saw (−1 to 1)',ts),field('Barrier shift you saw (−1 to 1)',bs)),field('Your approval',ap),
           el('div',{class:'wf-actions'},runBtn('Run the digital twin',()=>{if(obs.value===''){W.error='Enter the adoption you observed: the twin has no defaults.';render();return;}
             stage('digital',{observed_adoption:+obs.value,trust_shift:+ts.value,barrier_shift:+bs.value,approval_statement:ap.value.trim()||'Field observations entered in the workflow.'});})))));}
    if(d)parts.push(el('div',{class:'wf-substep'},el('h3',{text:'3 · Bayesian update and action ranking'}),
      done('bayes')?story('bayes'):el('div',{class:'wf-actions'},runBtn('Run the Bayesian update',()=>stage('bayes'))),
      done('bayes')?(done('rl')?story('rl'):el('div',{class:'wf-actions'},runBtn('Rank the actions',()=>stage('rl')))):null));
    return parts;
  },
  sandbox(){
    const s=W.sandbox;
    const parts=[el('div',{class:'wf-actions'},runBtn(s?'Run again':'Run the "no stoves" scenario',()=>act(async()=>{
      W.sandbox=await post('/engine/sandbox/counterfactual',{journey_id:W.journey.journey_id,scenario:'no_stoves',workspace_id:ws()});})))];
    if(s){const pts=v=>typeof v==='number'?(v*100).toFixed(1)+' points':'—';
      parts.push(el('div',{class:'callout warn'},icon('alert'),el('span',{text:s.banner})),
        el('div',{class:'wf-facts'},fact('With stoves (as observed)',pct(s.baseline?.final?.adoption)),fact('Without stoves',pct(s.counterfactual?.final?.adoption)),fact('Difference',pts(s.difference?.final_adoption))),
        el('div',{class:'wf-legend'},el('span',{class:'k a'},'With stoves'),el('span',{class:'k b'},'Without stoves')),
        overlay(s.baseline?.trajectory,s.counterfactual?.trajectory),
        el('p',{text:s.summary}),el('h3',{text:'Messages to test first'}),
        el('div',{class:'wf-drafts'},...(s.prebunks||[]).slice(0,3).map(m=>el('div',{class:'wf-draft'},el('h4',{text:`${m.rank}. Pre-bunk: ${m.target}`}),el('p',{text:m.text}),el('small',{class:'muted',text:`Messenger: ${m.messenger} · evidence: "${m.evidence_excerpt}"`})))),
        el('h3',{text:'Counter-narratives'}),
        el('div',{class:'wf-drafts'},...(s.counter_narratives||[]).slice(0,3).map(m=>el('div',{class:'wf-draft'},el('h4',{text:`${m.rank}. ${m.target}`}),el('p',{text:[m.acknowledge,m.correction,m.alternative_explanation,m.call_to_action].filter(Boolean).join(' ')})))),
        el('h3',{text:'Assumptions you can question'}),el('table',{class:'wf-table'},el('thead',{},el('tr',{},el('th',{text:'Assumption'}),el('th',{text:'Change'}),el('th',{text:'Why'}))),
          el('tbody',{},...(s.assumptions||[]).map(x=>el('tr',{},el('td',{text:x.name.replace(/_/g,' ')}),el('td',{text:`${x.parameter} ${x.operation} ${x.value}`}),el('td',{text:x.rationale}))))),details(s));}
    return parts;
  },
  counter(){
    const parts=[];
    if(!done('compartmental')||!done('agents'))return [el('p',{class:'muted',text:'Run the population and household models (step 5) first: the counter-narrative lab reads them.'})];
    parts.push(el('div',{class:'wf-substep'},el('h3',{text:'1 · Knowledge graph'}),done('graph')?story('graph'):el('div',{class:'wf-actions'},runBtn('Build the knowledge graph',()=>stage('graph')))));
    const ino=out('inoculation');
    parts.push(el('div',{class:'wf-substep'},el('h3',{text:'2 · Inoculation lab: draft counter-narratives'}),
      ino?el('div',{},story('inoculation'),drafts(ino),details(ino)):el('div',{class:'wf-actions'},runBtn('Draft counter-narratives',()=>stage('inoculation')))));
    return parts;
  },
  narratives(){
    const j=W.journey;if(!done('encoding'))return [el('p',{class:'muted',text:'Run encoding (step 4) first.'})];
    if(W.narr?.journey!==j.journey_id){loadNarr();return [el('p',{class:'muted',text:'Loading the narratives…'})];}
    const n=W.narr,parts=[];
    const upload=el('input',{type:'file',accept:'.json,application/json'});
    upload.onchange=()=>act(async()=>{const body=JSON.parse(await upload.files[0].text());await api(J(j.journey_id)+'/narratives/coding',{method:'PUT',body:JSON.stringify(body)});W.narr=null;},'Narrative coding saved.');
    if(!n.coding)return [el('p',{text:'No narrative coding yet. Upload a coding file (JSON: coder, codebook, codings with record_id, statement, type, direction, label, family, confidence and an optional arc per answer).'}),field('Narrative coding file',upload)];
    const c=n.clusters;if(c?.error)return [el('div',{class:'callout error'},icon('alert'),el('span',{text:c.error}))];
    const f2=v=>typeof v==='number'?v.toFixed(2):'—',stable=typeof c.stability_ari==='number'&&c.stability_ari>=0.7;
    parts.push(el('div',{class:'wf-facts'},fact('People (tellers)',c.tellers),fact('Narratives',c.narratives),fact('Families',c.families),fact('Groups (k)',c.k),
        fact('Stability',typeof c.stability_ari==='number'?`${f2(c.stability_ari)} · ${stable?'groups':'tendencies'}`:'not computed (too few people)'),fact('Silhouette',f2(c.silhouette))),
      el('p',{class:'muted',text:`Coding: ${n.coding.coder||'—'}${n.coding.codebook?' · codebook '+n.coding.codebook:''}. ${c.stability_note||''}`}),
      el('div',{class:'wf-row'},el('label',{class:'wf-field'},el('span',{text:'Look at a different number of groups'}),
        el('select',{onchange:e=>{W.narr=null;W.k=e.target.value?+e.target.value:null;render();}},el('option',{value:'',text:`Automatic (${c.k})`}),...[2,3,4,5,6,7,8].map(k=>el('option',{value:k,text:String(k),selected:W.k===k?'':undefined}))))),
      el('div',{class:'wf-clusters'},...c.clusters.map(x=>el('div',{class:'wf-cluster'},el('b',{text:`${x.cluster_id} · ${x.tellers} people · ${x.stance}`}),el('p',{text:x.name}),
        el('small',{class:'muted',text:`trust ${x.trust_mean?.toFixed?.(2)??'—'} · barrier ${x.barrier_mean?.toFixed?.(2)??'—'} · hearsay ${Math.round((x.hearsay_share||0)*100)}%`})))),
      el('div',{class:'wf-actions'},el('button',{type:'button',class:'btn',onclick:()=>local(gStatus,async()=>{const r=await fetch(apiBase+J(j.journey_id)+'/narratives/graphs'+(W.k?'?k='+W.k:''),{headers:headers()});
        if(!r.ok)throw Error(await errorText(r));gFrame.srcdoc=await r.text();gFrame.hidden=false;},'Graphs below.')},icon('list'),'Show the three graphs'),gStatus),gFrame);
    const ctx=el('select',{},el('option',{value:'no_stoves',text:'Participants did NOT receive stoves'}),el('option',{value:'with_stoves',text:'With stoves, as observed'}));
    parts.push(el('div',{class:'wf-substep'},el('h3',{text:'Narrative sandbox: counter-narratives'}),
      el('p',{class:'muted',text:'Drafts 3 counter-narratives for each narrative that leans away from clean cooking, from the participants\' own words, checks them (no zero-risk promises, fear or shame, never opening with the myth, quotes word for word) and tests each per site in the twin. With Claude reading allowed, the narratives and quotes are sent to Anthropic.'}),
      el('div',{class:'wf-actions'},ctx,runBtn('Draft and test counter-narratives',()=>act(async()=>{await post('/engine/sandbox/narratives',{journey_id:j.journey_id,workspace_id:ws(),context:ctx.value,generator:'auto',candidates_per_target:3,max_targets:4});W.narr=null;},'Counter-narratives drafted and tested.'))),
      n.runs.length?el('label',{class:'wf-field'},el('span',{text:'Results'}),el('select',{onchange:e=>{W.runId=e.target.value;W.run=null;render();}},...n.runs.map(r=>el('option',{value:r.run_id,selected:W.runId===r.run_id?'':undefined,text:`${(r.context||r.scenario||'').replace('_',' ')} · ${r.created_at?.slice(0,16).replace('T',' ')}`})))):null,
      runView()));
    return parts;
  },
  report(){
    const j=W.journey;const parts=[];
    if(done('policy'))parts.push(story('policy'),details(out('policy'),'Policy draft (full)'));
    else{const ap=el('input',{placeholder:'e.g. "I approve this draft for internal review."'});
      parts.push(field('Your approval of the policy draft',ap),el('div',{class:'wf-actions'},runBtn('Assemble the policy draft',()=>{if(ap.value.trim().length<2){W.error='Write your approval in your own words.';render();return;}stage('policy',{approval_statement:ap.value.trim()});})));}
    parts.push(el('div',{class:'wf-substep'},el('h3',{text:'Repeat this analysis'}),
      el('p',{class:'muted',text:'The recipe holds the notes, your decisions and scores, and every step\'s settings. Anyone with NDIM can load it with "Repeat from a recipe" (top right) and check they get the same numbers.'}),
      el('div',{class:'wf-actions'},el('button',{type:'button',class:'btn primary',onclick:()=>act(async()=>{
        const r=await api(J(j.journey_id)+'/recipe');const a=el('a',{href:URL.createObjectURL(new Blob([JSON.stringify(r,null,1)],{type:'application/json'})),download:`ndim-recipe-${j.journey_id.slice(0,8)}.json`});document.body.append(a);a.click();a.remove();},'Recipe downloaded. Keep it with the report.')},icon('down'),'Download the recipe'))));
    if(W.replay)parts.push(replayResult());
    return parts;
  },
};
const gStatus=el('span',{class:'wf-status'}),gFrame=el('iframe',{class:'wf-graphs',hidden:'',title:'Cluster map, story flow and site heatmap',sandbox:''});
async function loadNarr(){
  const j=W.journey,base=J(j.journey_id);
  const coding=await api(base+'/narratives/coding').catch(()=>null);
  const clusters=coding?await api(base+'/narratives/clusters'+(W.k?'?k='+W.k:'')).catch(err=>({error:err.message})):null;
  const runs=(await api(base+'/sandbox-runs').catch(()=>({runs:[]}))).runs.filter(r=>r.kind==='narratives');
  W.narr={journey:j.journey_id,coding,clusters,runs};if(runs.length&&!runs.some(r=>r.run_id===W.runId))W.runId=runs[0].run_id;render();
}
function runView(){
  if(!W.runId)return null;
  if(!W.run||W.run.run_id!==W.runId){api(J(W.journey.journey_id)+'/sandbox-runs/'+W.runId).then(r=>{W.run=r;render();}).catch(()=>{});return el('p',{class:'muted',text:'Loading the result…'});}
  const r=W.run,pts=v=>typeof v==='number'?(v*100).toFixed(1)+' pts':'—';
  return el('div',{class:'wf-runview'},el('div',{class:'callout warn'},icon('alert'),el('span',{text:r.banner})),
    el('h4',{text:'Best counter-narrative per site'}),
    el('table',{class:'wf-table'},el('thead',{},el('tr',{},el('th',{text:'Site'}),el('th',{text:'Best'}),el('th',{text:'Strategy'}),el('th',{text:'Gain (simulated)'}),el('th',{text:'Clear winner?'}))),
      el('tbody',{},...r.decision.map(d=>el('tr',{},el('td',{text:d.site}),el('td',{text:d.title}),el('td',{text:d.strategy.replace(/_/g,' ')}),el('td',{text:pts(d.gain)}),el('td',{text:d.clear_winner?'yes':'no: close runner-up'}))))),
    r.combined_campaign?el('p',{class:'muted',text:`Combined campaign: ${pts(r.combined_campaign.all_sites.central.gain)} (${pts(r.combined_campaign.all_sites.low.gain)} to ${pts(r.combined_campaign.all_sites.high.gain)}). ${r.combined_campaign.note}`}):null,
    el('h4',{text:`Candidates (${r.candidates.length} kept, ${r.rejected.length} rejected by the checks)`}),
    el('div',{class:'wf-drafts'},...r.candidates.map(c=>el('div',{class:'wf-draft'},el('h4',{text:`${c.title} · ${c.strategy.replace(/_/g,' ')} · answers ${c.target_id.replace(/-/g,' ')}`}),
      el('p',{text:c.story}),el('small',{class:'muted',text:`Messenger: ${c.messenger} · channel: ${c.channel} · why: ${c.mechanism} · gain ${pts(c.all_sites?.central?.gain)} (${pts(c.all_sites?.low?.gain)}–${pts(c.all_sites?.high?.gain)})`})))),
    r.rejected.length?el('details',{class:'wf-details'},el('summary',{text:`Why ${r.rejected.length} candidate(s) were rejected`}),el('ul',{class:'wf-list'},...r.rejected.map(x=>el('li',{text:`${x.title||x.strategy}: ${(x.problems||[]).join('; ')}`})))):null,
    el('p',{class:'wf-limits',text:'Levers are assumptions, adoption is simulated, trust and barrier come from the coding. A generated narrative is a hypothesis to test with people, not a proven message.'}));
}
function fact(label,value){return el('div',{class:'wf-fact'},el('small',{text:label}),el('b',{text:value??'—'}));}
function field(label,input){return el('label',{class:'wf-field'},el('span',{text:label}),input);}
function noteRow(r,editable){
  const lang={en:'English',rw:'Kinyarwanda',fr:'French',other:'Other'}[r.language]||r.language;
  return el('div',{class:'wf-note'},el('div',{class:'wf-note-head'},el('b',{text:`${r.admin_unit} · ${r.source_name} · ${r.period} · ${lang} · ${r.consent.replace('_',' ')}`}),
      editable?el('span',{class:'wf-note-btns'},el('button',{type:'button',class:'btn ghost',onclick:()=>{W.editing=r.record_id;render();}},icon('pencil'),'Edit'),
        el('button',{type:'button',class:'btn ghost',onclick:()=>{if(confirm('Remove this note from the analysis? Its text is deleted; only its fingerprint stays in the log.'))act(async()=>{await api(J(W.journey.journey_id)+'/records/'+r.record_id,{method:'DELETE'});await refresh();},'Note removed.');}},icon('trash'),'Remove')):null),
    el('p',{text:r.excerpt+(r.excerpt.length>=160?'…':'')}),r.translation_excerpt?el('p',{class:'wf-trans',text:'EN: '+r.translation_excerpt+(r.translation_excerpt.length>=160?'…':'')}):null);
}
// One editor for a note or transcript: text, language, English translation (drafted by Claude or offline NLLB), details.
function noteForm(init={},submit,cancel,submitLabel){
  const text=el('textarea',{rows:6,placeholder:'The note or transcript, in its original language'});text.value=init.text||'';
  const lang=el('select',{},el('option',{value:'en',text:'English'}),el('option',{value:'rw',text:'Kinyarwanda'}),el('option',{value:'fr',text:'French'}),el('option',{value:'other',text:'Other language'}));lang.value=init.language||'en';
  const tr=el('textarea',{rows:5,placeholder:'English translation (needed when the note is not in English)'});tr.value=init.translation_en||'';
  const checker=el('input',{placeholder:'Who checked the translation (required)',value:init.translation_checked_by||''});
  const place=el('input',{placeholder:'Place, e.g. Kicukiro / Niboye',value:init.admin_unit||''}),src=el('input',{placeholder:'Source, e.g. Interview 12',value:init.source_name||''}),period=el('input',{placeholder:'Period, e.g. 2026-Q4',value:init.period||''});
  const type=el('select',{},...[['interview','Interview'],['field_note','Field note'],['focus_group','Focus group'],['survey_open_text','Survey answer'],['citizen_report','Citizen report'],['document','Document']].map(([v,t])=>el('option',{value:v,text:t})));type.value=init.source_type||'field_note';
  const consent=el('select',{},el('option',{value:'synthetic',text:'Synthetic teaching example'}),el('option',{value:'research_use',text:'Research use confirmed'}),el('option',{value:'unconfirmed',text:'Permission not yet confirmed'}));consent.value=init.consent||'synthetic';
  const trStatus=el('span',{class:'wf-status'});
  const trBox=el('div',{class:'wf-trans-box'},el('div',{class:'wf-row'},el('span',{class:'wf-sub',text:'English translation'}),
      el('button',{type:'button',class:'btn ghost',onclick:()=>local(trStatus,async()=>{if(!text.value.trim())throw Error('Write or paste the transcript first.');
        const d=await post('/engine/transcribe/translate',{text:text.value.trim(),source_language:lang.value,consent:consent.value,topic:W.journey.topic});tr.value=d.translation||'';},'Draft translation ready. Read it against the original and correct it.')},icon('spark'),'Draft a translation'),trStatus),tr,checker);
  const sync=()=>{trBox.hidden=lang.value==='en';};lang.onchange=sync;sync();
  return el('div',{class:'wf-noteform'},el('div',{class:'wf-row'},field('Language of the note',lang),field('Kind',type),field('Permission',consent)),field('Note / transcript (edit freely)',text),trBox,
    el('div',{class:'wf-row'},place,src,period),
    el('div',{class:'wf-actions'},runBtn(submitLabel,()=>act(async()=>{
      const rec={text:text.value.trim(),admin_unit:place.value.trim(),source_name:src.value.trim(),period:period.value.trim(),language:lang.value,source_type:type.value,consent:consent.value};
      if(!rec.text||!rec.admin_unit||!rec.source_name||!rec.period)throw Error('Fill in the note, place, source and period.');
      if(rec.language!=='en'){if(!tr.value.trim()||!checker.value.trim())throw Error('A note that is not in English needs its English translation and the name of the person who checked it.');rec.translation_en=tr.value.trim();rec.translation_checked_by=checker.value.trim();}
      await submit(rec);await refresh();},submitLabel==='Save changes'?'Note saved and checked again. Decide on it again in the next step.':'Note added and checked.')),
      cancel?el('button',{type:'button',class:'btn ghost',onclick:cancel},'Cancel'):null));
}
function noteEditor(r){
  const box=el('div',{class:'wf-note editing'},el('p',{class:'muted',text:'Loading the full note…'}));
  api(J(W.journey.journey_id)+'/records/'+r.record_id).then(full=>box.replaceChildren(el('b',{text:'Editing: '+r.source_name}),
    noteForm(full,rec=>api(J(W.journey.journey_id)+'/records/'+r.record_id,{method:'PUT',body:JSON.stringify(rec)}).then(()=>{W.editing=null;}),()=>{W.editing=null;render();},'Save changes'))).catch(err=>{box.replaceChildren(el('p',{class:'bad',text:err.message}));});
  return box;
}
function keepOpen(name){return {...(W.open===name?{open:''}:{}),ontoggle:e=>{if(e.target.open)W.open=name;else if(W.open===name)W.open=null;}};}
function addTranscript(){
  return el('details',{class:'wf-adder',...keepOpen('transcript')},el('summary',{},icon('paste'),'Paste a note or transcript (English, Kinyarwanda or French)'),
    noteForm({source_type:'interview'},rec=>post(J(W.journey.journey_id)+'/evidence',{records:[rec]}),null,'Add this note'));
}
function frozenNote(){
  if(!done('encoding'))return null;
  return el('div',{class:'callout warn wf-frozen'},icon('lock'),el('span',{text:'This analysis has been encoded, so its notes, decisions and reader are frozen and the results stay true to them. To change anything, make an editable copy: same notes, decisions and scores, ready to edit and run again.'}),
    el('button',{type:'button',class:'btn',onclick:()=>act(async()=>{const c=await post(J(W.journey.journey_id)+'/copy',{});W.list=(await api(J())).journeys||[];await load(c.journey_id);W.step='evidence';render();},'Editable copy made. You are now working on the copy.')},icon('pencil'),'Make an editable copy'));
}
function setupEditor(){
  const j=W.journey,frozen=done('encoding');
  const title=el('input',{value:j.title||'',maxlength:120}),q=el('textarea',{rows:2,maxlength:1000});q.value=j.question;
  const topic=el('select',{disabled:frozen?'':undefined},...[['clean_cooking','Clean cooking'],['vaccines','Vaccines'],['ai_education','AI in the classroom'],['just_transition','Just transition']].map(([v,t])=>el('option',{value:v,text:t})));topic.value=j.topic;
  const enc=el('select',{disabled:frozen?'':undefined},...ENCODERS.map(e=>el('option',{value:e.id,text:e.name})));enc.value=j.encoder;
  if(frozen)q.disabled=true;
  return [field('Project title',title),field('Research question',q),el('div',{class:'wf-row'},field('Topic',topic),field('Who reads the notes',enc)),
    frozen?el('p',{class:'muted',text:'After encoding only the title can change. Make an editable copy to change the rest.'}):el('p',{class:'muted',text:'Changing the reader to Automatic or AI clears any human scores.'}),
    el('div',{class:'wf-actions'},runBtn('Save the setup',()=>act(async()=>{
      const body={title:title.value.trim()||undefined};if(!frozen)Object.assign(body,{question:q.value.trim(),topic:topic.value,encoder:enc.value});
      await api(J(j.journey_id),{method:'PATCH',body:JSON.stringify(body)});W.editSetup=false;W.list=(await api(J())).journeys||[];await refresh();},'Setup saved.')),
      el('button',{type:'button',class:'btn ghost',onclick:()=>{W.editSetup=false;render();}},'Cancel'))];
}
// CSV: one note per row; imported in batches of 10 with a preview first.
const CSV_COLS={text:['text','note','narrative','transcript'],admin_unit:['admin_unit','place','location','district','sector'],source_name:['source_name','source','interview','id'],
  period:['period','date','when'],consent:['consent','permission'],language:['language','lang'],source_type:['source_type','type'],translation_en:['translation_en','translation','english'],translation_checked_by:['translation_checked_by','checked_by','translator']};
function parseCsv(text){
  const rows=[];let row=[],cell='',q=false;text=text.replace(/^\uFEFF/,'');
  for(let i=0;i<text.length;i++){const c=text[i];
    if(q){if(c==='"'){if(text[i+1]==='"'){cell+='"';i++;}else q=false;}else cell+=c;}
    else if(c==='"')q=true;else if(c===','||c===';'&&!text.includes(',')){row.push(cell);cell='';}
    else if(c==='\n'||c==='\r'){if(c==='\r'&&text[i+1]==='\n')i++;row.push(cell);cell='';if(row.some(v=>v.trim()))rows.push(row);row=[];}
    else cell+=c;}
  row.push(cell);if(row.some(v=>v.trim()))rows.push(row);return rows;
}
function csvRecords(rows,defaults){
  const head=rows[0].map(h=>h.trim().toLowerCase());const col={};
  for(const [key,names] of Object.entries(CSV_COLS)){const i=head.findIndex(h=>names.includes(h));if(i>=0)col[key]=i;}
  if(col.text===undefined)throw Error('The CSV needs a "text" column (the note itself). Download the template to see the columns.');
  return rows.slice(1).map((r,n)=>{const get=k=>col[k]!==undefined?(r[col[k]]||'').trim():'';
    const rec={text:get('text'),admin_unit:get('admin_unit')||defaults.place,source_name:get('source_name')||`${defaults.source} ${n+1}`,period:get('period')||defaults.period,
      consent:['synthetic','research_use','unconfirmed'].includes(get('consent'))?get('consent'):defaults.consent,language:['en','rw','fr','other'].includes(get('language'))?get('language'):'en'};
    const st=get('source_type');if(['field_note','interview','focus_group','survey_open_text','citizen_report','document'].includes(st))rec.source_type=st;
    if(rec.language!=='en'&&get('translation_en')){rec.translation_en=get('translation_en');rec.translation_checked_by=get('translation_checked_by')||defaults.checker||'';}
    const problems=[];if(!rec.text)problems.push('no text');if(!rec.admin_unit)problems.push('no place');if(!rec.period)problems.push('no period');
    if(rec.language!=='en'&&!(rec.translation_en&&rec.translation_checked_by))problems.push('non-English without a checked translation');
    if(rec.text.length>20000)problems.push('longer than 20,000 characters');
    return {rec,problems};});
}
function addCsv(){
  const file=el('input',{type:'file',accept:'.csv,text/csv'}),place=el('input',{placeholder:'Default place (if the CSV has none)'}),period=el('input',{placeholder:'Default period, e.g. 2026-Q4'}),source=el('input',{placeholder:'Source prefix, e.g. Interview',value:'Note'});
  const consent=el('select',{},el('option',{value:'synthetic',text:'Synthetic teaching example'}),el('option',{value:'research_use',text:'Research use confirmed'}),el('option',{value:'unconfirmed',text:'Permission not yet confirmed'}));
  const preview=el('div',{class:'wf-csv-preview'});let parsed=null;
  const read=async()=>{preview.replaceChildren();parsed=null;W.error='';if(!file.files[0])return;
    try{parsed=csvRecords(parseCsv(await file.files[0].text()),{place:place.value.trim(),period:period.value.trim(),source:source.value.trim()||'Note',consent:consent.value});}
    catch(err){preview.append(el('p',{class:'bad',text:err.message}));return;}
    const good=parsed.filter(p=>!p.problems.length).length,batches=Math.ceil(good/10);
    preview.append(el('p',{class:'wf-sub',text:`${parsed.length} row(s): ${good} ready, ${parsed.length-good} with problems. Import will run in ${batches} batch(es) of up to 10.`}),
      el('table',{class:'wf-table'},el('thead',{},el('tr',{},el('th',{text:'#'}),el('th',{text:'Place'}),el('th',{text:'Source'}),el('th',{text:'Period'}),el('th',{text:'Note'}),el('th',{text:'Check'}))),
        el('tbody',{},...parsed.slice(0,60).map((p,i)=>el('tr',{},el('td',{text:String(i+1)}),el('td',{text:p.rec.admin_unit||'—'}),el('td',{text:p.rec.source_name}),el('td',{text:p.rec.period||'—'}),
          el('td',{text:p.rec.text.slice(0,90)+(p.rec.text.length>90?'…':'')}),el('td',{class:p.problems.length?'bad':'',text:p.problems.join('; ')||'✓'}))))));};
  for(const x of [file,place,period,source,consent])x.addEventListener('change',read);
  const progress=el('span',{class:'wf-sub'});
  return el('details',{class:'wf-adder',...keepOpen('csv')},el('summary',{},icon('file'),'Upload a CSV (bulk, 10 at a time)'),
    el('p',{class:'muted',text:'One note per row. Columns: text (required), place, source, period, consent, language, translation_en, translation_checked_by. Missing place, period or permission use the defaults below.'}),
    el('div',{class:'wf-row'},file,el('button',{type:'button',class:'btn ghost',onclick:downloadTemplate},icon('down'),'CSV template')),
    el('div',{class:'wf-row'},place,period,source,consent),preview,
    el('div',{class:'wf-actions'},runBtn('Import the ready rows',()=>act(async()=>{
      if(!parsed)throw Error('Choose a CSV file first.');const good=parsed.filter(p=>!p.problems.length).map(p=>p.rec);
      if(!good.length)throw Error('No rows are ready: fix the problems shown in the preview.');
      const total=Math.ceil(good.length/10);
      for(let b=0;b<total;b++){progress.textContent=`Importing batch ${b+1} of ${total}…`;W.note=progress.textContent;
        await post(J(W.journey.journey_id)+'/evidence',{records:good.slice(b*10,b*10+10)});}
      await refresh();},`CSV imported in batches of 10. Check and decide the notes in the next step.`)),progress));
}
function addSample(){
  const pick=el('select',{},el('option',{value:'',text:'Loading samples…'}));
  api('/engine/samples').then(c=>{W.samples=c.datasets||c.samples||c;pick.replaceChildren(...W.samples.map((d,i)=>el('option',{value:i,text:`${d.title||d.name} (${d.records.length} notes)`})));}).catch(()=>{});
  return el('details',{class:'wf-adder',...keepOpen('sample')},el('summary',{},icon('file'),'Use a sample dataset (synthetic)'),pick,
    el('div',{class:'wf-actions'},runBtn('Add the sample notes',()=>act(async()=>{const d=W.samples?.[+pick.value];if(!d)throw Error('Choose a sample.');
      await post(J(W.journey.journey_id)+'/evidence',{records:d.records});await refresh();},'Sample notes added and checked.'),false)));
}
function addRecording(){
  const file=el('input',{type:'file',accept:'audio/*,.mp3,.m4a,.wav,.ogg,.webm,.flac'}),lang=el('select',{},el('option',{value:'rw',text:'Kinyarwanda'}),el('option',{value:'en',text:'English'}),el('option',{value:'fr',text:'French'}));
  const draft=el('textarea',{rows:5,placeholder:'The draft transcript appears here. Correct it while listening.'}),tr=el('textarea',{rows:4,placeholder:'English translation (needed for non-English notes)'}),checker=el('input',{placeholder:'Who checked the translation'});
  const place=el('input',{placeholder:'Place'}),src=el('input',{placeholder:'Source, e.g. Interview 12'}),period=el('input',{placeholder:'Period'});
  const consent=el('select',{},el('option',{value:'synthetic',text:'Synthetic teaching example'}),el('option',{value:'research_use',text:'Research use confirmed'}),el('option',{value:'unconfirmed',text:'Permission not yet confirmed'}));
  const player=el('audio',{controls:'',hidden:''});const recStatus=el('span',{class:'wf-status'});
  file.onchange=()=>{if(file.files[0]){player.src=URL.createObjectURL(file.files[0]);player.hidden=false;}};
  return el('details',{class:'wf-adder',...keepOpen('recording')},el('summary',{},icon('clip'),'Add an interview recording'),
    el('p',{class:'muted',text:'The recording is transcribed on the server and deleted straight away; only the text you correct is kept.'}),
    el('div',{class:'wf-row'},file,lang),player,
    el('div',{class:'wf-actions'},runBtn('Make a draft transcript',()=>local(recStatus,async()=>{
      if(!file.files[0])throw Error('Choose a recording.');const fd=new FormData();fd.append('file',file.files[0]);fd.append('language',lang.value);fd.append('send_confirmed','true');
      const h=headers();delete h['Content-Type'];h['X-NDIM-Access-Token']=state.token;const r=await fetch(apiBase+'/engine/transcribe',{method:'POST',headers:h,body:fd});
      if(!r.ok)throw Error(await errorText(r));const d=await r.json();draft.value=d.text||d.transcript||'';},'Draft ready. Correct it while listening.'),false),
      runBtn('Translate to English',()=>local(recStatus,async()=>{if(!draft.value.trim())throw Error('Make or type the transcript first.');
        const d=await post('/engine/transcribe/translate',{text:draft.value.trim(),source_language:lang.value==='en'?'other':lang.value,consent:consent.value,topic:W.journey.topic});tr.value=d.translation||'';},'Draft translation ready. A person must check it.'),false),recStatus),
    draft,tr,checker,el('div',{class:'wf-row'},place,src,period,consent),
    el('div',{class:'wf-actions'},runBtn('Add as a note',()=>act(async()=>{
      if(!draft.value.trim()||!place.value.trim()||!src.value.trim()||!period.value.trim())throw Error('Fill in the transcript, place, source and period.');
      const rec={text:draft.value.trim(),admin_unit:place.value.trim(),source_name:src.value.trim(),period:period.value.trim(),consent:consent.value,source_type:'interview',language:lang.value};
      if(lang.value!=='en'){if(!tr.value.trim()||!checker.value.trim())throw Error('A non-English note needs its English translation and the name of who checked it.');rec.translation_en=tr.value.trim();rec.translation_checked_by=checker.value.trim();}
      await post(J(W.journey.journey_id)+'/evidence',{records:[rec]});await refresh();},'Recording added as a note.'))));
}
function humanForm(){
  const accepted=W.journey.records.filter(r=>r.review?.decision==='accept');
  const coder=el('input',{placeholder:'Your name or initials',value:W.coder||state.me?.name||''});coder.oninput=()=>W.coder=coder.value;
  const rows=accepted.map(r=>{const c=W.codes[r.record_id]||(W.codes[r.record_id]={trust:0.5,barrier:0.33,themes:'',note:''});
    const slider=(key,label)=>{const o=el('output',{text:c[key].toFixed(2)});const s=el('input',{type:'range',min:0,max:1,step:0.01,value:c[key],oninput:e=>{c[key]=+e.target.value;o.textContent=c[key].toFixed(2);}});return el('label',{class:'wf-slider'},el('span',{},label,' ',o),s);};
    const themes=el('input',{placeholder:'Themes, comma separated (e.g. affordability, safety)',value:c.themes,oninput:e=>c.themes=e.target.value});
    return el('div',{class:'wf-code'},el('b',{text:`${r.admin_unit} · ${r.source_name}`}),el('p',{text:r.excerpt+(r.excerpt.length>=160?'…':'')}),
      el('div',{class:'wf-row'},slider('trust','Trust'),slider('barrier','Barrier')),themes);});
  return [el('h3',{text:'Your scores'}),el('p',{class:'muted',text:'Trust: 0 = no trust in the stove, programme or messenger; 1 = full trust. Barrier: 0 = nothing stands in the way; 1 = adoption is blocked. 0.5 / 0.33 is "says nothing either way".'}),
    field('Coder',coder),...rows,el('div',{class:'wf-actions'},runBtn('Save my scores',()=>act(async()=>{
      if((W.coder||coder.value).trim().length<2)throw Error('Enter your name or initials as the coder.');
      await post(J(W.journey.journey_id)+'/human-codes',{coder:(W.coder||coder.value).trim(),codes:accepted.map(r=>({record_id:r.record_id,trust:W.codes[r.record_id].trust,barrier:W.codes[r.record_id].barrier,themes:W.codes[r.record_id].themes.split(',').map(t=>t.trim()).filter(Boolean)}))});
      await refresh();},'Scores saved. Now run encoding.'),false))];
}
function overlay(a,b){
  if(!a?.length||!b?.length)return null;const w=520,h=120,n=Math.max(a.length,b.length)-1;
  const line=(t,c,dash)=>`<polyline points="${t.map((p,i)=>`${(i/n*w).toFixed(1)},${(h-(p.adoption||0)*h).toFixed(1)}`).join(' ')}" fill="none" stroke="${c}" stroke-width="2.5" ${dash?'stroke-dasharray="6 5"':''}/>`;
  const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');svg.setAttribute('viewBox',`0 0 ${w} ${h}`);svg.setAttribute('class','wf-curve');svg.setAttribute('preserveAspectRatio','none');
  svg.innerHTML=line(a,'var(--accent)')+line(b,'var(--muted)',true);return svg;
}
function compareTable(enc){
  const h=enc.human,c=enc.claude;if(!h&&!(c&&c.comparison?.length))return null;
  const rows=h?h.comparison:c.comparison;const cols=h?['human',h.machine,'used']:['keyword','claude'];
  const t=el('table',{class:'wf-table'},el('thead',{},el('tr',{},el('th',{text:'Note'}),...cols.map(k=>el('th',{text:k==='used'?'Used by models':k[0].toUpperCase()+k.slice(1)})))),
    el('tbody',{},...rows.map(r=>el('tr',{},el('td',{text:r.admin_unit||'note'}),...cols.map(k=>el('td',{text:r[k]?`trust ${(+r[k].trust).toFixed(2)} · barrier ${(+r[k].barrier).toFixed(2)}`:'—'}))))));
  return el('div',{},h?.agreement?el('div',{class:'wf-facts'},fact('Trust gap (human vs '+h.machine+')',h.agreement.trust_mean_gap.toFixed(2)),fact('Barrier gap',h.agreement.barrier_mean_gap.toFixed(2))):null,
    h?.agreement?el('p',{class:'muted',text:h.agreement.reading}):null,t);
}
function drafts(ino){
  const label={prebunk:'Pre-bunk',refutation:'Refutation',counter_feed:'Counter-message'};
  return el('div',{class:'wf-drafts'},...(ino.drafts||[]).map(d=>el('div',{class:'wf-draft'},el('h4',{text:`${label[d.type]||d.type}: ${d.title}`}),el('p',{text:d.text}))),
    el('p',{class:'wf-limits',text:'Drafts for human review and editing. NDIM never posts, never targets named people, and counter-messages must be truthful and cite evidence.'}));
}
async function replayFile(f){
  if(!f)return;await act(async()=>{const recipe=JSON.parse(await f.text());W.replay=await post('/engine/journeys/replay',{recipe,workspace_id:ws()});
    await load(W.replay.journey_id);W.step='report';W.list=(await api(J())).journeys||[];},'Recipe repeated as a new analysis. The comparison is below.');
}
function replayResult(){
  const r=W.replay;return el('div',{class:'wf-substep'},el('h3',{text:r.all_same?'Repeat matches the original':'Repeat differs from the original'}),
    el('p',{class:'muted',text:`Repeatable: ${r.repeatable||'—'}.${r.code_changed?' NDIM\'s code has changed since the original ran, which can explain differences.':''}`}),
    el('table',{class:'wf-table'},el('thead',{},el('tr',{},el('th',{text:'Number'}),el('th',{text:'Original'}),el('th',{text:'Repeat'}),el('th',{text:'Same?'}))),
      el('tbody',{},...r.comparison.map(x=>el('tr',{},el('td',{text:x.item}),el('td',{text:String(x.original??'—')}),el('td',{text:String(x.repeat??'—')}),el('td',{text:x.same?'✓ same':'✗ differs'}))))));
}
// ---------- wiring ----------
$('view-chat').onclick=()=>show(false);
$('view-workflow').onclick=()=>show(true);
$('new-chat').addEventListener('click',()=>show(false));
$('threads').addEventListener('click',()=>{if(document.body.dataset.view==='workflow')show(false);});
if(new URLSearchParams(location.search).get('view')==='workflow')setTimeout(()=>show(true),600);
})();
