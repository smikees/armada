let mcSetIcon='';
function mcSetTab(t){['app','realm','user'].forEach(function(x){
    var p=document.getElementById('st-'+x+'-pane');if(p)p.style.display=(x===t)?'block':'none';
    var b=document.getElementById('st-tab-'+x);if(b)b.setAttribute('aria-selected',x===t?'true':'false');});
  try{localStorage.setItem('mc-settab',t);}catch(e){}}
function mcSettingsCancel(){location.reload();}
function mcSettingsSaved(kind){const el=document.getElementById(kind+'-saved');
  if(el)el.style.display='flex';}
// Form preferences wait for the sticky Save action. Connection, Telegram, update and test
// buttons are commands and still take effect when clicked.
function mcAppValues(){
  const byId=id=>document.getElementById(id);
  const checked=id=>!!byId(id)?.checked;
  const fonts={};document.querySelectorAll('.mc-fontpick select').forEach(el=>fonts[el.dataset.role]=el.value);
  return {channels:{inapp:checked('st-ch-inapp'),desktop:checked('st-ch-desktop'),telegram:checked('st-ch-telegram')},
    mode:document.querySelector('input[name="mc-mode"]:checked')?.value||'system',
    theme:document.querySelector('.mc-themecard[data-selected="true"]')?.dataset.themeId||'',
    fonts:fonts,fontSize:Number(byId('mc-font-size')?.value||13),startupSound:checked('st-startup-sound'),tray:checked('st-keep-tray'),auto:checked('st-update-auto'),
    alexander:{model:byId('alexander-model')?.value||'',effort:byId('alexander-effort')?.value||'',verbosity:byId('alexander-verbosity')?.value||'standard'}};
}
const mcAppInitial=mcAppValues();
window.addEventListener('armada-font-size',event=>{
  if(event.detail.persisted)mcAppInitial.fontSize=event.detail.defaultSize;
});
// Preview on this page; the sticky Save persists it, and Cancel reloads the saved mode.
function mcPreviewMode(mode){
  const dark=mode==='dark'||(mode==='system'&&!!window.matchMedia?.('(prefers-color-scheme: dark)').matches);
  document.documentElement.classList.toggle('armada-dark',dark);
  document.body.classList.toggle('armada-dark',dark);
}
const mcModeMedia=window.matchMedia?.('(prefers-color-scheme: dark)');
if(mcModeMedia?.addEventListener)mcModeMedia.addEventListener('change',()=>{
  const mode=document.querySelector('input[name="mc-mode"]:checked')?.value;
  if(mode==='system')mcPreviewMode(mode);
});
let mcAppAlexanderEdited=false;
document.addEventListener('change',e=>{
  if(['alexander-model','alexander-effort','alexander-verbosity'].includes(e.target.id))mcAppAlexanderEdited=true;
});
function mcSelectTheme(id){
  document.querySelectorAll('.mc-themecard').forEach(el=>{
    const on=el.dataset.themeId===id;
    el.dataset.selected=on?'true':'false';
    el.setAttribute('aria-pressed',String(on));
    el.style.borderColor=on?'var(--color-accent)':'var(--color-divider)';
    el.style.background=on?'var(--color-accent-100)':'var(--color-surface)';
    const label=el.querySelector('[data-theme-caption]');
    if(label)label.textContent=on?'selected':'\u200b';
  });
  const card=document.querySelector('.mc-themecard[data-theme-id="'+id+'"]');
  if(!card?.dataset.themeFonts)return;
  let style=document.getElementById('mc-vtheme');
  if(!style){style=document.createElement('style');style.id='mc-vtheme';document.head.appendChild(style);}
  style.textContent=card.dataset.themeCss||'';
  const preset=JSON.parse(card.dataset.themeFonts);
  document.querySelectorAll('.mc-fontpick select').forEach(select=>{
    select.value=preset['font_'+select.dataset.role];select.dispatchEvent(new Event('change',{bubbles:true}));
    const families=JSON.parse(select.dataset.families);
    document.documentElement.style.setProperty('--font-'+select.dataset.role,families[select.value]);
    document.body.style.setProperty('--font-'+select.dataset.role,families[select.value]);
  });
  const size=document.getElementById('mc-font-size');
  if(size){size.value=String(preset.font_size_default);size.dispatchEvent(new Event('change',{bubbles:true}));}
  const hint=document.getElementById('mc-font-msg');
  if(hint)hint.textContent='Preview — Save to apply.';
}
async function mcAppPost(url,body){
  const response=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const result=await response.json();
  if(!result.ok)throw Error(result.error||'Could not save.');
  return result;
}
async function mcSaveAppSettings(){
  const msg=document.getElementById('app-msg'),button=document.querySelector('#st-app-pane .mc-settings-actions .btn-primary');
  const dirty=window.mcDirtyCapture?.(button);
  const next=mcAppValues(),old=mcAppInitial;
  if(button)button.disabled=true;
  if(msg){msg.style.color='var(--text-muted)';msg.textContent='Saving…';}
  try{
    if(JSON.stringify(next.channels)!==JSON.stringify(old.channels)){
      const body={};Object.keys(next.channels).forEach(k=>body['notify_'+k]=next.channels[k]);
      await mcAppPost('/api/save-channels',body);
    }
    if(next.mode!==old.mode)await mcAppPost('/api/save-appearance',{mode:next.mode});
    if(next.theme&&next.theme!==old.theme)await mcAppPost('/api/save-appearance',{theme:next.theme});
    for(const role of Object.keys(next.fonts)){
      if(next.theme!==old.theme||next.fonts[role]!==old.fonts[role])await mcAppPost('/api/save-appearance',{font_role:role,font:next.fonts[role]});
    }
    if(next.theme!==old.theme||next.fontSize!==old.fontSize)await mcFontSize.saveDefault(next.fontSize);
    if(next.startupSound!==old.startupSound)await mcAppPost('/api/save-appearance',{startup_sound:next.startupSound});
    if(next.tray!==old.tray)await mcAppPost('/api/tray-setting',{on:next.tray});
    if(next.auto!==old.auto)await mcAppPost('/api/update-auto',{on:next.auto});
    if(mcAppAlexanderEdited){
      await mcAppPost('/api/alexander-settings',next.alexander);
    }
    window.mcDirtySaved?.(dirty);mcSettingsSaved('app');if(msg)msg.textContent='Saved.';
    mcKeepScroll();setTimeout(()=>location.reload(),650);
  }catch(e){if(msg){msg.style.color='var(--status-bad)';msg.textContent='Could not save all changes: '+e.message+' Some earlier changes may have saved.';}
    if(button)button.disabled=false;}
}
// ?tab=realm|user|app (a link from Alexander or Help) wins over the remembered tab
(function(){try{var q=new URLSearchParams(location.search).get('tab');
  var t=(q&&['realm','user','app'].indexOf(q)>=0)?q:localStorage.getItem('mc-settab');if(t)mcSetTab(t);
  if(location.hash==='#st-telegram')requestAnimationFrame(function(){document.getElementById('st-telegram')?.scrollIntoView({block:'start'});});
  }catch(e){}})();
function mcPickSetIcon(el){mcSetIcon=el.dataset.icon;
  document.querySelectorAll('.mc-seticon').forEach(s=>s.style.background=s.dataset.icon===mcSetIcon?'var(--text-12)':'');
  const cur=document.getElementById('st-iconcur');if(cur)cur.innerHTML=el.innerHTML;}
async function mcSaveRealmSettings(){
  const dirty=window.mcDirtyCapture?.('#st-realm-pane .mc-settings-actions .btn-primary');const m=document.getElementById('st-msg');m.textContent='saving…';
  const p={
    name:(document.getElementById('st-realmname')||{}).value||'',
    default_model:document.getElementById('st-model').value,
    default_effort:document.getElementById('st-effort').value,
    default_fallback_model:document.getElementById('st-fallback').value,
    default_max_budget_usd:document.getElementById('st-maxbudget').value,icon:mcSetIcon||'',
    timezone:(document.getElementById('st-tz')||{}).value||'',
    env:Object.fromEntries(Array.from(document.querySelectorAll('[data-env-field]'),el=>[el.dataset.envField,el.value])),
    default_verbosity:(document.getElementById('st-verbosity')||{}).value||'',
    run_controls:window.mcRunControlValues?.(''),
    inbox:mcA2APayload(),
    notifications:mcNotifPayload()};
  try{const r=await(await fetch('/api/save-realm-settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(p)})).json();
    if(!r.ok)throw Error(r.error||'failed');
    window.mcDirtySaved?.(dirty);mcSettingsSaved('realm');m.textContent='Saved.';
    mcKeepScroll();setTimeout(()=>location.reload(),650);
  }catch(e){m.textContent='error: '+e.message;}}
async function mcSetAllAgentDefaults(button){
  const selected=id=>{const el=document.getElementById(id);return {value:el.value,label:el.selectedOptions[0]?.textContent||el.value};};
  const model=selected('st-model'),thinking=selected('st-effort'),verbosity=selected('st-verbosity');
  const realm=button.dataset.realmName;
  const detail='Do you want to set '+model.label+' · '+thinking.label+' · '+verbosity.label.split(' — ')[0]+
    ' for all the agents in '+realm+' realm?';
  button.disabled=true;
  try{
    if(!await window.mcConfirm('Set for all agents?',detail,{ok:'Set for all agents',primary:true}))return;
    const msg=document.getElementById('st-all-agents-msg');
    msg.style.color='var(--text-muted)';msg.textContent='Setting for all agents…';
    try{
      const result=await mcAppPost('/api/set-all-agent-defaults',{
        model:model.value,effort:thinking.value,verbosity:verbosity.value});
      msg.style.color='var(--status-ok)';msg.textContent='Set for '+result.agents+' agents.';
    }catch(e){msg.style.color='var(--status-bad)';msg.textContent=e.message;}
  }finally{button.disabled=false;}
}

// --- Telegram -----------------------------------------------------------------
// Each step reloads on success: the panel is a state machine (no token → token but no chat →
// connected) and re-rendering it server-side is simpler and less wrong than patching it here.
function mcTgMsg(t,bad){const m=document.getElementById('st-tg-msg');if(!m)return;
  m.textContent=t||'';m.style.color=bad?'var(--status-bad)':'var(--text-muted)';}
async function mcTgPost(url,body,btn,working){
  if(btn)btn.disabled=true; mcTgMsg(working||'working…');
  try{const r=await(await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify(body||{})})).json();
    if(btn)btn.disabled=false;
    if(!r.ok){mcTgMsg(r.error||'That didn\'t work.',true);return null;}
    return r;
  }catch(e){if(btn)btn.disabled=false;mcTgMsg('Could not reach ARMADA: '+e,true);return null;}}
async function mcTgToken(btn){
  const el=document.getElementById('st-tg-token');const v=(el&&el.value||'').trim();
  if(!v){mcTgMsg('Paste the token BotFather gave you.',true);return;}
  const r=await mcTgPost('/api/telegram-token',{token:v},btn,'checking the token with Telegram…');
  if(r){if(el)el.value='';location.reload();}}
async function mcTgEnv(btn){
  const el=document.getElementById('st-tg-env');const v=(el&&el.value||'').trim();
  if(!v){mcTgMsg('Give the path to the file holding the token.',true);return;}
  const r=await mcTgPost('/api/telegram-env',{path:v},btn,'reading that file…');
  if(r)location.reload();}
async function mcTgLink(btn){
  const r=await mcTgPost('/api/telegram-link',{},btn,'looking for your message…');
  if(r)location.reload();}
async function mcTgTest(btn){
  const r=await mcTgPost('/api/notify-test',{channel:'telegram'},btn,'sending…');
  if(r)mcTgMsg('Sent — check Telegram.');}
async function mcTgForget(btn){
  if(!await mcConfirm('Disconnect Telegram?',
      'ARMADA will forget the bot and stop answering messages. Your bot itself is untouched.',
      {confirm:'Disconnect',danger:true}))return;
  const r=await mcTgPost('/api/telegram-forget',{},btn,'disconnecting…');
  if(r)location.reload();}
// --- agent-to-agent defaults -----------------------------------------------
// The realm switch plus the two values every agent inherits when its own setting says "inherit".
// Returns undefined if the section isn't on the page, so an older layout can't clear the settings.
function mcA2APayload(){
  const t=document.getElementById('st-a2a');
  if(!t)return undefined;
  return {enabled:t.checked,
          cadence:(document.getElementById('st-a2a-cadence')||{}).value||'',
          accepts:(document.getElementById('st-a2a-accepts')||{}).value||''};}
// --- desktop notifications -------------------------------------------------
// The event x channel grid. Sent whole so unticking the last box in a row persists as "off"
// instead of falling back to the default and switching itself back on.
function mcNotifPayload(){
  const boxes=document.querySelectorAll('.st-notif');
  if(!boxes.length)return undefined;              // section not rendered
  const m={};
  boxes.forEach(function(c){
    const ev=c.dataset.ev,ch=c.dataset.ch;
    (m[ev]=m[ev]||{})[ch]=c.checked;});
  const x=document.getElementById('st-notif-cross');
  return x?{matrix:m,cross_realm:x.checked}:{matrix:m};}
// Clicking a column heading ticks the whole column, or clears it if it's already full — the usual
// select-all behaviour, without needing a separate control per column.
function mcNotifCol(ch){
  const boxes=[...document.querySelectorAll('.st-notif[data-ch="'+ch+'"]')];
  if(!boxes.length)return;
  const target=!boxes.every(function(c){return c.checked;});
  boxes.forEach(function(c){c.checked=target;});}
async function mcNotifTest(b,ch){const m=document.getElementById('st-notif-msg');
  b.disabled=true;m.style.color='var(--text-muted)';m.textContent='sending…';
  try{const r=await(await fetch('/api/notify-test',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({channel:ch||'desktop'})})).json();
    if(r.ok){m.textContent='sent'+(r.detail?' — '+r.detail:'');
      // ring the bell straight away rather than waiting for its next poll
      if(window.mcBellRefresh)window.mcBellRefresh();}
    else{m.style.color='var(--status-bad)';m.textContent=r.error||'could not send';}}
  catch(e){m.style.color='var(--status-bad)';m.textContent='error: '+e;}
  b.disabled=false;}
// --- realm lifecycle -------------------------------------------------------------------------
function mcRealmSay(t,bad){const m=document.getElementById('st-msg');
  if(!m)return; m.style.color=bad?'var(--status-bad)':'var(--text-muted)'; m.textContent=t;}
async function mcRealmExport(b){
  b.disabled=true;mcRealmSay('building the archive — this can take a moment…');
  try{const r=await(await fetch('/api/realm-export',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'})).json();
    if(r.ok){const mb=(r.bytes/1048576).toFixed(1);const sec=(r.secrets_left_out||[]);
      let message=(r.complete?'Export saved and verified: ':'Incomplete export saved and verified: ')+
        r.files+' files ('+mb+' MB). Shown in your file manager.';
      if(r.skipped_n)message+=' '+r.skipped_n+' files or folders could not be copied: '+
        (r.skipped||[]).slice(0,3).join(', ')+(r.skipped_n>3?', ...':'')+'.';
      if(r.changed_n)message+=' '+r.changed_n+' paths changed during the copy.';
      if(!r.complete)message+=' Review the manifest, finish active work and export again.';
      message+=' This is a live copy, not a snapshot of one moment.';
      if(sec.length)message+=' Credential files left out: '+sec.slice(0,3).join(', ')+(r.secrets_left_out_n>3?', ...':'')+'.';
      mcRealmSay(message,!r.complete);}
    else mcRealmSay(r.error||'export failed',true);}
  catch(e){mcRealmSay('export failed: '+e,true);}
  b.disabled=false;}
async function mcRealmArchive(b,path){
  if(!await mcConfirmBox('Archive this realm?',
      'All agent and system jobs will be switched off. The realm disappears from the list, but its '+
      'folder and history stay in place. You can add it back later with New realm.','Archive',false))return;
  b.disabled=true;
  try{const r=await(await fetch('/api/realm-archive',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({path:path})})).json();
    if(r.ok){mcRealmSay('archived — removed from the list');setTimeout(function(){location.href='/';},700);}
    else mcRealmSay(r.error||'could not archive',true);}
  catch(e){mcRealmSay('could not archive: '+e,true);}
  b.disabled=false;}
async function mcRealmDelete(b,path,name){
  const typed=await mcConfirmBox('Delete this realm?',
    'This deletes the folder and everything in it — every agent\'s memory, every thread, every '+
    'artefact. On Windows it goes to the Recycle Bin, but nothing in ARMADA will bring it back.\n\n'+
    'Export it first if you might want it later.','Delete realm',true,name);
  if(!typed)return;
  b.disabled=true;mcRealmSay('deleting…');
  try{const r=await(await fetch('/api/realm-delete',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({path:path,confirm:typed})})).json();
    if(r.ok){mcRealmSay(r.recycled?'deleted — it\'s in your Recycle Bin':'deleted');
      setTimeout(function(){location.href='/';},900);}
    else mcRealmSay(r.error||'could not delete',true);}
  catch(e){mcRealmSay('could not delete: '+e,true);}
  b.disabled=false;}
// Thin adapter onto the app's shared dialog (confirm.js, loaded on every page) so realm actions
// and everything else use one implementation. With `mustType`, the button stays dead until the
// name is typed back — a mis-click can't reach the destructive path.
function mcConfirmBox(title,detail,okLabel,danger,mustType){
  return window.mcConfirm(title,detail,{ok:okLabel,danger:danger,mustType:mustType});
}
// --- app root ----------------------------------------------------------------------------------
// Saving re-runs the preflight for the realm you're looking at, because moving the root can put
// that realm outside it — better to say so immediately than at 03:00.
async function mcRootSave(b){
  const inp=document.getElementById('st-approot'),m=document.getElementById('st-approot-msg');
  if(!inp||!m)return; b.disabled=true; m.style.color='var(--text-muted)'; m.textContent='saving…';
  try{
    const r=await(await fetch('/api/set-approot',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({root:inp.value.trim()})})).json();
    if(!r.ok){m.style.color='var(--status-bad)';m.textContent=r.error||'could not save';}
    else{
      const pf=r.preflight||{};
      if(!inp.value.trim()){m.style.color='var(--status-warn)';
        m.textContent='Cleared — set a root folder before adding a realm.';}
      else if(pf.held){m.style.color='var(--status-bad)';
        m.textContent='Saved, but this realm can’t run: '+(pf.summary||'');}
      else{m.style.color='var(--text-muted)';m.textContent='Saved. Every realm lives in here.';}
    }
  }catch(e){m.style.color='var(--status-bad)';m.textContent='error: '+e;}
  b.disabled=false;}
// --- workspace root ---------------------------------------------------------------------------
// The one machine-specific thing a realm carries. Saving it re-runs the preflight server-side, so
// pointing a restored realm at the right folder lifts the scheduler hold in the same click.
async function mcWsSave(b){
  const inp=document.getElementById('st-ws'),m=document.getElementById('st-ws-msg');
  if(!inp||!m)return; b.disabled=true; m.style.color='var(--text-muted)'; m.textContent='saving…';
  try{
    const r=await(await fetch('/api/set-workspace',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({workspace:inp.value.trim()})})).json();
    if(!r.ok){m.style.color='var(--status-bad)';m.textContent=r.error||'could not save';}
    else{
      const pf=r.preflight||{};
      if(!inp.value.trim()) {m.style.color='var(--text-muted)';m.textContent='Cleared.';}
      else if(pf.held){m.style.color='var(--status-bad)';
        m.textContent='Saved, but this realm still can’t run: '+(pf.summary||'');}
      else {m.style.color='var(--text-muted)';
        m.textContent='Saved. '+((pf.warnings&&pf.warnings.length)?pf.summary:'This realm is ready to run.');}
    }
  }catch(e){m.style.color='var(--status-bad)';m.textContent='error: '+e;}
  b.disabled=false;}

// Rewrites the owner's own prompt text across every job, so it previews first and says exactly
// what it would touch. App-native dialog, like every other confirmation.
async function mcWsMigrate(b){
  const m=document.getElementById('st-ws-mig'); b.disabled=true;
  m.style.color='var(--text-muted)'; m.textContent='checking…';
  try{
    const p=await(await fetch('/api/workspace-migrate',{method:'POST',
      headers:{'Content-Type':'application/json'},body:'{}'})).json();
    if(!p.ok){m.style.color='var(--status-bad)';m.textContent=p.error||'nothing to do';b.disabled=false;return;}
    if(!p.refs){m.textContent='Nothing to change — no job uses a full path.';b.disabled=false;return;}
    const top=(p.files||[]).slice(0,8).map(f=>'  • '+f.path+'  ('+f.refs+')').join('\n');
    const more=(p.files||[]).length>8?('\n  …and '+((p.files||[]).length-8)+' more'):'';
    const bad=(p.failed||[]).length?('\n\nSkipped (would not stay valid): '+p.failed.map(f=>f.path).join(', ')):'';
    m.textContent='';
    const go=await window.mcConfirm('Make '+p.refs+' path references portable?',
      'Replaces '+p.root+' with {workspace} in '+p.changed+' job file(s). ARMADA fills the real '+
      'folder in when each job runs, so the jobs keep working here and also work if this realm '+
      'moves to another computer.\n\n'+top+more+bad+
      '\n\nThread history and memory are left exactly as they are.',{ok:'Rewrite '+p.changed+' file(s)'});
    if(!go){b.disabled=false;return;}
    m.textContent='rewriting…';
    const r=await(await fetch('/api/workspace-migrate',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({apply:true,old_root:p.root})})).json();
    m.style.color=r.ok?'var(--text-muted)':'var(--status-bad)';
    m.textContent=r.ok?('Done — '+r.refs+' reference(s) in '+r.changed+' job(s) now use {workspace}.')
                      :(r.error||'failed');
  }catch(e){m.style.color='var(--status-bad)';m.textContent='error: '+e;}
  b.disabled=false;}
// Update & Restart / Restart to update — the one path, in updbar.js (5.4): an installed copy puts
// the checked release in place, a development checkout pulls from git.
function mcUpd(b){return window.mcUpdateNow(b,document.getElementById("mc-updmsg"));}
// Restart the local server in place (re-exec) so it reloads the current on-disk code. No git pull —
// this is the path for local development / when no update channel is configured.
async function mcRestart(b){const m=document.getElementById("mc-updcheck");if(b)b.disabled=true;m.style.color="var(--text-muted)";m.textContent="restarting…";
  try{await fetch("/restart",{method:"POST"});}catch(e){}
  let n=0;const t=setInterval(async()=>{n++;try{await fetch("/api/realm",{cache:"no-store"});clearInterval(t);location.reload();}catch(e){if(n>50){clearInterval(t);m.textContent="taking longer than expected — reload manually";if(b)b.disabled=false;}}},400);}
function mcChangelog(show){mcPrepareDialog('mc-changelog',show);}
async function mcCheckUpd(b){const m=document.getElementById('mc-updcheck');m.textContent='checking…';m.style.color='var(--text-muted)';b.disabled=true;
  const box=document.getElementById('mc-updbox'),um=document.getElementById('mc-updmsg'),ub=document.getElementById('mc-updbtn');
  try{const j=await(await fetch('/api/check-update')).json();
    if(j.installed){                                   // an installed copy: signed GitHub releases (5.4)
      if(j.staged){m.textContent='';box.style.display='block';um.textContent=j.detail||('v'+j.staged+' is ready');
        if(ub)ub.lastChild.textContent='Restart to update';if(window.mcUpdCheck)window.mcUpdCheck();}
      else if(j.needs_installer){m.innerHTML='';const a=document.createElement('a');a.href=j.url;a.target='_blank';a.rel='noopener';
        a.style.color='var(--color-accent)';a.textContent='v'+j.latest+' needs the new installer — get it ↗';m.appendChild(a);}
      else if(!j.ok){m.textContent=j.error||'check failed';m.style.color='var(--status-bad)';}
      else{mcUpToDate(m);}
    }
    else if(j.newer){m.textContent='';m.style.color='var(--color-accent)';
      box.style.display='block';
      um.textContent=(j.behind?('v'+(j.latest||'?')+' available — '+j.behind+' commit(s) behind'):'a newer version is available');}
    else if(j.error){var e=j.error;var local=/upstream|remote/i.test(e);m.textContent=local?'local build — no update channel (use Restart to load local changes)':('error: '+e);m.style.color='var(--text-muted)';}
    else{mcUpToDate(m);}
  }catch(e){m.textContent='error: '+e;}b.disabled=false;}
// "✓ Using the latest version" (Mihai, v0.99.66) — the answer to Check for updates when there's
// nothing newer, including before the first release is published.
function mcUpToDate(m){m.style.color='var(--status-ok)';m.style.display='inline-flex';m.style.alignItems='center';m.style.gap='4px';
  const t=document.getElementById('mc-ico-ok');m.innerHTML=(t?t.innerHTML:'')+'<span>Using the latest version</span>';}
// The automatic-updates switch (Settings → App → Advanced; 5.4).
async function mcUpdAuto(el){const m=document.getElementById('mc-updauto-msg');
  try{const r=await(await fetch('/api/update-auto',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({on:el.checked})})).json();
    if(m)m.textContent=r.ok?(el.checked?'On — new versions install themselves.':'Off — use Check for updates when you want one.'):(r.error||'failed');}
  catch(e){if(m)m.textContent='error: '+e;el.checked=!el.checked;}}
async function mcKeepTray(el){const m=document.getElementById('mc-tray-msg');
  try{const r=await(await fetch('/api/tray-setting',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({on:el.checked})})).json();
    if(m)m.textContent=r.ok?'Saved.':(r.error||'Could not save.');if(!r.ok)el.checked=!el.checked;}
  catch(e){if(m)m.textContent='Could not save.';el.checked=!el.checked;}}
// --- scroll preservation across the reloads that apply a theme / colour mode ----------------
// Applying a theme re-renders the whole page, which otherwise drops you back at the top — with
// the theme picker near the bottom of Settings, that means losing your place on every click.
function mcScroller(){
  const d=document.scrollingElement||document.documentElement;
  if(d&&d.scrollHeight>d.clientHeight+2)return d;
  let best=null;                       // otherwise find the real scrolling container
  document.querySelectorAll('div').forEach(function(el){
    const o=getComputedStyle(el).overflowY;
    if((o==='auto'||o==='scroll')&&el.scrollHeight>el.clientHeight+2&&
       (!best||el.scrollHeight>best.scrollHeight))best=el;});
  return best||d;}
function mcKeepScroll(){try{sessionStorage.setItem('mc-setscroll',String(mcScroller().scrollTop));}catch(e){}}
(function(){try{
  const v=sessionStorage.getItem('mc-setscroll');
  if(v===null)return;
  sessionStorage.removeItem('mc-setscroll');
  const y=parseInt(v,10)||0;
  // wait two frames so fonts/layout have settled, or we'd scroll a page that's still growing
  const go=function(){requestAnimationFrame(function(){requestAnimationFrame(function(){
    const s=mcScroller();if(s)s.scrollTop=y;});});};
  if(document.readyState==='complete')go();else window.addEventListener('load',go);
}catch(e){}})();
async function mcSetTheme(id){
  mcKeepScroll();
  try{const r=await(await fetch('/api/save-appearance',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({theme:id})})).json();
    if(r.ok){location.reload();}else{mcAlert('error: '+(r.error||'failed'));}}catch(e){mcAlert('error: '+e);}}
// The mode is saved on the server, next to the theme — it used to be written to localStorage and
// never read back, so it applied to the page this navigated to and was lost on the next click.
// 'system' is resolved in the browser by a boot script in the page head, so there's no ?dark flag
// and no flash.
async function mcSetMode(v){
  mcKeepScroll();
  try{const r=await(await fetch('/api/save-appearance',{method:'POST',
        headers:{'Content-Type':'application/json'},body:JSON.stringify({mode:v})})).json();
    if(!r.ok){mcAlert('error: '+(r.error||'failed'));return;}
  }catch(e){mcAlert('error: '+e);return;}
  location.href=location.pathname;}
// --- notification channels (per machine) ----------------------------------------------------
async function mcSaveChannels(){
  const m=document.getElementById('st-ch-msg');
  const p={};
  ['inapp','desktop','telegram'].forEach(function(c){
    const el=document.getElementById('st-ch-'+c);
    if(el)p['notify_'+c]=!!el.checked;});
  if(m){m.style.color='var(--text-muted)';m.textContent='saving…';}
  try{const r=await(await fetch('/api/save-channels',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(p)})).json();
    if(m)m.textContent=r.ok?'saved ✓':('error: '+(r.error||'failed'));}
  catch(e){if(m){m.style.color='var(--status-bad)';m.textContent='error: '+e;}}}
// Preview the sample only. Save/Cancel have the same meaning as the other appearance controls.
async function mcPreviewFont(sel){
  const role=sel.dataset.role, slug=sel.value, fams=JSON.parse(sel.dataset.families);
  const fam=fams[slug], m=document.getElementById('mc-font-msg');
  if(m) m.textContent='loading…';
  try{
    const name=fam.split(',')[0];
    await Promise.all([400,500,600,700].map(w=>document.fonts.load(w+' 1em '+name)));
  }catch(e){ /* Use the declared fallback if the font cannot load. */ }
  if(sel.value!==slug)return; // A slower font load must not replace a newer choice.
  document.querySelector('.mc-fontsample')?.style.setProperty('--font-'+role,fam);
  if(m)m.textContent='Preview — Save to apply.';
}

async function mcDevelopment(action,id){
  const field=name=>document.getElementById('dev-'+name);
  const msg=field('message');
  try{
    const body={action,id};
    if(action==='grant'){
      for(const key of ['agent','project','path','publisher'])body[key]=field(key).value.trim();
      body.network=field('network').checked;
    }
    const result=await mcAppPost('/api/development',body);
    const grants=field('grants'),events=field('events');
    grants.replaceChildren();events.replaceChildren();
    function line(parent,text){
      const p=document.createElement('p');p.textContent=text;parent.append(p);return p;
    }
    if(!result.grants.length)line(grants,'No agents have development access.');
    for(const grant of result.grants){
      const row=line(grants,[grant.agent,grant.project,grant.path,grant.network?'Online':'Offline',
        grant.publisher?'Publication requires review':'No publishing'].join(' · ')+' ');
      const revoke=document.createElement('button');
      revoke.type='button';revoke.className='btn btn-secondary btn-sm';revoke.textContent='Revoke';
      revoke.addEventListener('click',()=>mcDevelopment('revoke',grant.id));row.append(revoke);
    }
    for(const event of result.events)line(events,[event.time,event.agent,event.project,event.action,event.detail].join(' · '));
    if(!result.events.length)line(events,'No development activity yet.');
    msg.textContent=action==='grant'?'Access granted.':action==='revoke'?'Access revoked.':'';
  }catch(error){msg.textContent=error.message;}
}
if(document.getElementById('mc-development'))mcDevelopment('status');
