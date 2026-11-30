const $ = id => document.getElementById(id);
const state = { status: 'offline', channels: [], contacts: {}, events: [], stats: {}, info: {}, device: {}, last_hops: {} };
let activeTab = 'terminal', pausedEvents = [], scopeChannel = '';
let selection = null, paused = false, sending = false, backendOnline = false, historyVersion = 0;
let messageRows = [], olderAvailable = false, connectionError = false;
let scopeSaving = false, defaultScopeDirty = false, channelScopeDirty = false;
let knownScopeSaving = false;
let channelSaving = false, contactSaving = false;
let autoAddSaving = false, autoAddDraft = null;
const autoAddFields = {
  all_types:'auto-add-all-types', chat:'auto-add-chat', repeater:'auto-add-repeater',
  room:'auto-add-room', sensor:'auto-add-sensor', max_hops:'auto-add-hops', replace_oldest:'auto-add-replace-oldest'
};
let pathHashSaving = false, pathHashDirty = false;
let multiAcksSaving = false, multiAcksDirty = false;
let roomSaving = false, discoveryBusy = false, repeaterBusy = false;
let traceBusy=false;
let companionCliBusy=false;
const traceDraft=[''];
const traceStatuses={sending:'Wird gesendet',waiting:'Warte auf Antwort',complete:'Vollständig',partial:'Messwerte fehlen',timeout:'Keine Antwort innerhalb der Wartezeit',interrupted:'Unterbrochen',unconfirmed:'Sendestatus unbestätigt'};
const drafts = new Map();
const encoder = new TextEncoder();
const statusNames = {offline:'Offline', connecting:'Verbinde …', connected:'Verbunden', reconnecting:'Neuverbindung …'};
const eventNames = {AUTH_LOGIN:'Anmeldung',DISCOVER_RESPONSE:'DISCOVER-Antwort', DISCOVER_SENT:'DISCOVER gesendet', RX_LOG_DATA:'Funkpaket', RAW_DATA:'Rohdaten', ADVERTISEMENT:'Advertisement', NEW_CONTACT:'Neuer Kontakt', PATH_UPDATE:'Route aktualisiert', ACK:'Bestätigung', MESSAGE_SENT:'Nachricht gesendet', CHANNEL_MSG_RECV:'Channel-Nachricht', CONTACT_MSG_RECV:'Direktnachricht', CONNECTED:'Verbunden', CONNECTION_ERROR:'Verbindungsfehler', TRACE_DATA:'Route / Trace'};
function node(tag, className, text) { const el = document.createElement(tag); if(className) el.className=className; if(text!==undefined) el.textContent=text; return el; }
function error(message) { $('error').textContent=message || ''; $('error').hidden=!message; }
async function api(path, body, keepalive=false) {
  const payload=body===undefined?undefined:JSON.stringify(body);
  const response=await fetch(path, payload===undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json','X-Meshcore-Client':'web'},body:payload,keepalive:keepalive&&payload.length<16000});
  const result=await response.json();
  if(!response.ok) throw new Error(typeof result.detail==='string'?result.detail:'Die Anfrage konnte nicht verarbeitet werden.');
  return result;
}
function contactName(key) { const found=Object.entries(state.contacts).find(([k])=>k.startsWith(key)); return found?.[1]?.adv_name || key; }
function roomAuthor(key) {
  if(!key) return 'Absender unbekannt';
  const matches=Object.entries(state.contacts).filter(([k])=>k.startsWith(key));
  return matches.length===1 ? (matches[0][1].adv_name||key) : `Absender ${key}`;
}

function keyFor(s) {return s ? `${s.kind}:${s.target}` : '';}
const navigationStorageKey='meshcore-navigation-v1';
const themeStorageKey='meshcore-theme';
const terminalDefaults={theme:document.documentElement.dataset.theme,sort:'abc',read:{},opened:{}};
let navigation=terminalDefaults, savedTerminalSettings=null, pendingTerminalSettings={}, savingTerminalSettings=null;

function legacyTerminalSettings() {
  const legacy={};
  try {
    const theme=localStorage.getItem(themeStorageKey);
    if(['dark-green','dark-blue','light'].includes(theme))legacy.theme=theme;
    const saved=JSON.parse(localStorage.getItem(navigationStorageKey));
    if(['abc','recent'].includes(saved?.sort))legacy.sort=saved.sort;
    for(const name of ['read','opened']) {
      const entries=Object.entries(saved?.[name]||{}).filter(([key,value])=>
        key.length>0&&key.length<=512&&Number.isSafeInteger(value)&&value>0);
      if(entries.length)legacy[name]=Object.fromEntries(entries);
    }
  } catch {} // Storage may be unavailable.
  return Object.keys(legacy).length?legacy:null;
}

function mergeTerminalSettings(base, changes) {
  const merged={...base,...changes};
  for(const name of ['read','opened']) {
    merged[name]={...base[name]};
    for(const [key,value] of Object.entries(changes[name]||{})) {
      if(value>(merged[name][key]||0))merged[name][key]=value;
    }
  }
  return merged;
}

function renderTerminalSettings() {
  const legacy=savingTerminalSettings?.legacy||pendingTerminalSettings.legacy||{};
  const base=mergeTerminalSettings(legacy,savedTerminalSettings||{});
  navigation=mergeTerminalSettings(mergeTerminalSettings({...terminalDefaults,...base},
    savingTerminalSettings||{}),pendingTerminalSettings);
  applyTheme(navigation.theme);
  $('conversation-sort').value=navigation.sort;
  renderNav();
}

function applyTerminalSettings(saved) {
  if(!Number.isSafeInteger(saved.revision))throw new Error('Ungültige Terminal-Einstellungen.');
  if(saved.revision<(savedTerminalSettings?.revision||0))return;
  if(!savedTerminalSettings) {
    const legacy=legacyTerminalSettings();
    if(legacy)pendingTerminalSettings.legacy=legacy;
  }
  savedTerminalSettings=saved;
  renderTerminalSettings();
}

async function loadTerminalSettings() {
  try {
    applyTerminalSettings(await api('/api/terminal-settings'));
    flushTerminalSettings();
  } catch {} // The event stream reloads the settings when it reconnects.
}

async function flushTerminalSettings() {
  if(!savedTerminalSettings||savingTerminalSettings||!Object.keys(pendingTerminalSettings).length)return;
  // Only one write can be in flight, so a slow response cannot reorder this browser's edits.
  const changes=savingTerminalSettings=pendingTerminalSettings;
  pendingTerminalSettings={};
  const failure='Die Terminal-Einstellungen konnten nicht gespeichert werden.';
  let saved=false;
  try {
    applyTerminalSettings(await api('/api/terminal-settings',changes,!changes.legacy));
    if(changes.legacy) {
      try {
        localStorage.removeItem(themeStorageKey);
        localStorage.removeItem(navigationStorageKey);
      } catch {}
    }
    if($('error').textContent===failure)error(null);
    saved=true;
  } catch {
    pendingTerminalSettings=mergeTerminalSettings(changes,pendingTerminalSettings);
    error(failure);
  } finally {
    savingTerminalSettings=null;
    renderTerminalSettings();
  }
  if(saved)flushTerminalSettings();
}

function saveTerminalSettings(changes) {
  pendingTerminalSettings=mergeTerminalSettings(pendingTerminalSettings,changes);
  renderTerminalSettings();
  flushTerminalSettings();
}
function navigationKey(s) {
  return JSON.stringify([state.host,state.port,s.kind,s.target,s.kind==='channel'?s.name:null]);
}
function conversationInfo(s) {
  const target=s.kind==='channel'?s.target:s.target.slice(0,12);
  return (state.conversations||[]).find(c=>c.kind===s.kind&&c.target===target)||{};
}
function sortConversations(items) {
  return items.sort((a,b)=>{
    if(navigation.sort==='recent') {
      const activity=s=>Math.max(Number(navigation.opened[navigationKey(s)])||0,(conversationInfo(s).last_activity||0)*1000);
      const difference=activity(b)-activity(a);
      if(difference)return difference;
    }
    return a.name.replace(/^#/,'').localeCompare(b.name.replace(/^#/,''),'de',{sensitivity:'base'})||a.target.localeCompare(b.target);
  });
}
function markVisibleRead() {
  const list=$('messages');
  if(!list.getClientRects().length)return;
  if(activeTab!=='terminal'||!selection||document.visibilityState!=='visible'||list.scrollHeight-list.scrollTop-list.clientHeight>=120)return;
  const latest=Math.max(0,...messageRows.filter(m=>m.direction==='in').map(m=>m.id));
  const key=navigationKey(selection);
  if(latest>(navigation.read[key]||0))saveTerminalSettings({read:{[key]:latest}});
}
$('conversation-sort').value=navigation.sort;
$('conversation-sort').onchange=()=>saveTerminalSettings({sort:$('conversation-sort').value});
$('theme-select').value=navigation.theme;
$('theme-select').onchange=()=>saveTerminalSettings({theme:$('theme-select').value});
$('messages').addEventListener('scroll',markVisibleRead);
document.addEventListener('visibilitychange',markVisibleRead);
function showConversationKind() {
  const kind=$('conversation-kind').value;
  for(const [id,value] of [['channels','channel'],['contacts','dm'],['rooms','room']]) $(id).hidden=kind!==value;
}
$('conversation-kind').onchange=showConversationKind;
function renderConversationList(id,items,empty) {
  const list=$(id), conversations=sortConversations(items);
  const signature=JSON.stringify(conversations.map(s=>[s,(conversationInfo(s).incoming_id||0)>(Number(navigation.read[navigationKey(s)])||0)]));
  // Preserve focus and scroll position when the conversation list has not changed.
  if(list.dataset.items!==signature) {
    const buttons=conversations.map(s=>{
      const unread=(conversationInfo(s).incoming_id||0)>(Number(navigation.read[navigationKey(s)])||0);
      const button=node('button','nav-item',s.name);
      button.type='button';
      button.dataset.target=s.target;
      if(unread) {
        button.dataset.unread='true';
        button.setAttribute('aria-label',`${s.name}, ungelesene Nachrichten`);
        const dot=node('span','unread-dot');
        dot.setAttribute('aria-hidden','true');
        dot.title='Ungelesene Nachrichten';
        button.append(dot);
      }
      button.onclick=()=>openChat(s);
      return button;
    });
    list.replaceChildren(...(buttons.length?buttons:[node('p','nav-empty',empty)]));
    list.dataset.items=signature;
  }
  for(const button of list.querySelectorAll('button')) {
    const active=items.some(s=>s.target===button.dataset.target&&keyFor(s)===keyFor(selection));
    button.classList.toggle('active',active);
    if(active)button.setAttribute('aria-current','true');
    else button.removeAttribute('aria-current');
  }
}
function renderNav() {
  $('conversation-return').hidden=!selection;
  const channels=state.channels.map(c=>({kind:'channel',target:String(c.index),name:c.name}));
  const contacts=Object.entries(state.contacts).filter(([,c])=>c.type===1).map(([target,c])=>({kind:'dm',target,name:c.adv_name||target,unknown:!!c.unknown}));
  const rooms=Object.entries(state.contacts).filter(([,c])=>c.type===3).map(([target,c])=>({kind:'room',target,name:c.adv_name||target,unknown:!!c.unknown}));
  renderConversationList('channels',channels,'Keine Channels geladen');
  renderConversationList('contacts',contacts,'Keine Chat-Kontakte geladen');
  renderConversationList('rooms',rooms,'Keine Roomserver geladen');
  showConversationKind();
}
function applyState(data) {
  const previousStatus=state.status;
  Object.assign(state,data); backendOnline=true;
  if(selection && ['dm','room'].includes(selection.kind) && !state.contacts[selection.target]) {
    rememberDraft();selection=null;historyVersion++;messageRows=[];
    showTab(activeTab);
  }
  if(selection?.kind==='channel'&&!state.channels.some(c=>String(c.index)===selection.target&&c.name===selection.name)) {
    drafts.delete(keyFor(selection));selection=null;historyVersion++;messageRows=[];
    showTab(activeTab);
  }
  if(selection&&previousStatus!==state.status)updateChatKey();
  $('endpoint').textContent=`${state.host}:${state.port}`;
  $('device-name').textContent=state.info.name||'Dein Companion';
  const info=[['Adresse',`${state.host}:${state.port}`],['Gerät',state.info.name||state.device.model||'—'],['Firmware',state.device.ver||'—'],['Frequenz',state.info.radio_freq ? `${state.info.radio_freq} MHz`:'—'],['Rauschpegel',state.stats.STATS_RADIO?.noise_floor!==undefined?`${state.stats.STATS_RADIO.noise_floor} dBm`:'—']];
  $('radio-info').replaceChildren(...info.map(([key,value])=>{const row=node('div');row.append(node('dt','',key),node('dd','',value));return row;}));
  updateConnection(); renderNav(); if(!paused) renderEvents();
  renderLastHops();
  renderRouteDiagnostics();
  renderScopes();
  renderPathHash();
  renderMultiAcks();
  renderChannelManager();
  if(state.error) {connectionError=true;error(`Verbindung: ${state.error} · Erneuter Versuch erfolgt automatisch.`);}
  else if(connectionError) {connectionError=false;error(null);}
}
function updateConnection() {
  const connected=backendOnline&&state.status==='connected';
  $('connection-status').textContent=backendOnline?statusNames[state.status]:'Server nicht erreichbar';
  $('device-dot').classList.toggle('online',connected);
  $('connect').hidden=connected;
  $('connect').disabled=!backendOnline||state.status!=='offline';
  $('connect').textContent=connected?'Verbunden':state.status==='offline'?'Verbinden':'Verbinde …';
  $('refresh').disabled=!connected;
  updateComposer();
  renderScopes();
  renderPathHash();
  renderMultiAcks();
  renderChannelManager();
  renderRoom();
  renderKnownScopes();
  renderDiscoveries();
  renderTrace();
  renderContactManager();
  renderRepeater();
  renderCompanionCli();
}
function commandHistory(input, getKey) {
  // Session-only: CLI commands can contain credentials. Never persist them.
  const histories=new Map();
  let key, entries=[], index=0, draft='';
  function reset() {index=entries.length;draft='';}
  function sync() {
    const next=getKey();
    if(next===key)return;
    if(key!==undefined)input.value='';
    key=next;
    if(!histories.has(key)) {
      if(histories.size>=50)histories.delete(histories.keys().next().value);
      histories.set(key,[]);
    }
    entries=histories.get(key);reset();
  }
  input.title='Kommandohistorie: ↑ / ↓ (nur in diesem Browser-Tab)';
  input.addEventListener('input',()=>{sync();reset();});
  input.addEventListener('keydown',event=>{
    if(input.disabled||event.isComposing||event.ctrlKey||event.altKey||event.metaKey||event.shiftKey||!['ArrowUp','ArrowDown'].includes(event.key))return;
    sync();
    if(!entries.length)return;
    event.preventDefault();
    if(index===entries.length)draft=input.value;
    index=Math.max(0,Math.min(entries.length,index+(event.key==='ArrowUp'?-1:1)));
    input.value=index===entries.length?draft:entries[index];
    input.setSelectionRange(input.value.length,input.value.length);
    // Refresh send-button validation without resetting the history cursor.
    input.oninput?.();
  });
  return {sync,remember(value) {
    sync();
    if(value.trim()&&entries.at(-1)!==value) {
      entries.push(value);
      if(entries.length>50)entries.shift();
    }
    reset();
  }};
}
const companionHistoryKey=()=>state.info.public_key||`${state.host}:${state.port}`;
const companionCommandHistory=commandHistory($('companion-command'),companionHistoryKey);
const repeaterCommandHistory=commandHistory($('repeater-command'),()=>JSON.stringify([companionHistoryKey(),$('repeater-target').value]));
function renderCompanionCli() {
  companionCommandHistory.sync();
  const available=Number(state.device['fw ver'])>=14;
  const connected=backendOnline&&state.status==='connected';
  $('companion-command').disabled=!connected||!available||companionCliBusy;
  const value=$('companion-command').value;
  $('companion-send').disabled=$('companion-command').disabled||!value.trim()||encoder.encode(value).length>160;
  if(!connected) $('companion-cli-status').textContent='Companion nicht verbunden.';
  else if(!available) $('companion-cli-status').textContent='Companion-CLI benötigt Firmware 1.18 oder neuer (Protokoll v14).';
  else $('companion-cli-status').textContent=companionCliBusy?'Warte auf CLI-Antwort …':'';
}
$('companion-command').oninput=renderCompanionCli;
$('companion-cli-clear').onclick=()=>{$('companion-replies').textContent='';};
$('companion-command-form').onsubmit=async e=>{
  e.preventDefault();
  if($('companion-send').disabled)return;
  const command=$('companion-command').value;
  companionCommandHistory.remember(command);
  companionCliBusy=true;$('companion-command').value='';renderCompanionCli();
  const output=$('companion-replies');
  try {
    const result=await api('/api/companion/cli',{command});
    output.textContent=(output.textContent+result.text+'\n').slice(-16000);
  } catch(e) {output.textContent=(output.textContent+e.message+'\n').slice(-16000);}
  finally {companionCliBusy=false;renderCompanionCli();output.scrollTop=output.scrollHeight;if(!$('companion-command').disabled)$('companion-command').focus();}
};
function renderDiscoveries() {
  const connected=backendOnline&&state.status==='connected';
  $('discover').disabled=!connected||discoveryBusy;
  $('discover').textContent=discoveryBusy?'Bitte warten …':'DISCOVER aussenden';
  const entries=Object.entries(state.discovered||{}).sort((a,b)=>b[1].last_seen-a[1].last_seen);
  $('discovered-count').textContent=entries.length;
  const search=$('discovered-search').value.toLowerCase();
  const list=$('discovered-list');
  const expanded=new Set([...list.querySelectorAll('details[open]')].map(el=>el.dataset.key));
  list.replaceChildren();
  for(const [key,entry] of entries) {
    const contact=entry.contact||{}, name=contact.adv_name||key.slice(0,16);
    if(!`${name} ${key}`.toLowerCase().includes(search))continue;
    const row=node('tr'), identity=node('td','device-identity');
    const keyText=node('small','device-key',key);
    keyText.title=key;
    const details=node('details');details.dataset.key=key;details.open=expanded.has(key);
    details.append(node('summary','',name),keyText);
    identity.append(details);
    const type={1:'Chat',2:'Repeater',3:'Roomserver',4:'Sensor'}[contact.type]||'Unbekannt';
    const seen=new Date(entry.last_seen*1000);
    const timestamp=node('td','device-seen',seen.toLocaleString('de-DE',{day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit'}));
    timestamp.title=seen.toLocaleString('de-DE');
    row.append(identity,node('td','device-type',type),node('td','device-source',(entry.sources||[]).join(' + ')||'—'),timestamp);
    const discovery=entry.observations?.DISCOVER_RESPONSE;
    for(const [field,label] of [['SNR','Antwort bei dir'],['SNR_in','Anfrage beim Gerät']]) {
      const value=discovery?.payload?.[field];
      const signal=node('td','numeric',Number.isFinite(value)?value.toLocaleString('de-DE'):'—');
      const description=`${label}: ${Number.isFinite(value)?value.toLocaleString('de-DE')+' dB':'nicht verfügbar'}`;
      signal.setAttribute('aria-label',description);
      signal.title=description+(discovery?` · DISCOVER: ${new Date(discovery.time*1000).toLocaleString('de-DE')}`:'');
      row.append(signal);
    }
    const saved=state.contacts[key]&&!state.contacts[key].unknown;
    const complete=key.length===64&&[1,2,3,4].includes(contact.type);
    const action=node('td','device-action');
    if(saved||!complete) {
      action.append(node('span','contact-state',saved?'Gespeichert':'Unvollständig'));
      action.title=saved?'Im Kontaktbuch':'Warte auf vollständige Daten';
    } else {
      const button=node('button','table-action','Speichern');
      button.setAttribute('aria-label','Als Kontakt speichern');
      button.title=`${name} als Kontakt speichern`;
      button.disabled=!connected||discoveryBusy;
      button.onclick=()=>discoveryAction('/api/discovered/save',{target:key},'Kontakt im Companion gespeichert und bestätigt.');
      action.append(button);
    }
    row.append(action);list.append(row);
  }
  if(!list.children.length) {
    const row=node('tr'), cell=node('td','discovery-empty',entries.length?'Keine passenden Geräte.':'Noch keine Geräte empfangen. DISCOVER senden oder ADVERTs abwarten.');
    cell.colSpan=7;row.append(cell);list.append(row);
  }
}
async function discoveryAction(path, body, success) {
  if(discoveryBusy)return;
  discoveryBusy=true;renderDiscoveries();error(null);$('discovery-feedback').textContent='';
  try {applyState(await api(path,body));$('discovery-feedback').textContent=success;}
  catch(e){error(e.message);}
  finally{discoveryBusy=false;renderDiscoveries();}
}
$('discover').onclick=()=>discoveryAction('/api/discover',{},'DISCOVER gesendet. Empfangene Antworten erscheinen automatisch in der Liste.');
$('discovered-search').oninput=renderDiscoveries;

function renderRoom() {
  const visible=selection?.kind==='room';
  $('room-login-form').hidden=!visible;
  if(!visible)return;
  const room=state.rooms?.[selection.target]||{}, online=backendOnline&&state.status==='connected';
  const busy=roomSaving||room.status==='logging_in';
  $('room-status').textContent={logging_in:'Anmeldung läuft …',logged_in:room.can_post?'Anmeldung bestätigt · Schreiben erlaubt':'Anmeldung bestätigt · Nur lesen',failed:'Anmeldung fehlgeschlagen',disconnected:'Nicht angemeldet'}[room.status]||'Nicht angemeldet';
  $('room-password').disabled=!online||busy||selection.unknown;
  $('room-login').disabled=!online||busy||room.pending_send||selection.unknown;
  $('room-logout').disabled=!online||roomSaving||selection.unknown||!['logged_in','logging_in'].includes(room.status);
  $('room-feedback').textContent=room.error||'';
}
$('room-login-form').onsubmit=async e=>{
  e.preventDefault();if($('room-login').disabled)return;
  const target=selection.target,password=$('room-password').value;
  $('room-password').value='';roomSaving=true;renderRoom();error(null);
  try{applyState(await api('/api/rooms/login',{target,password}));}
  catch(e){error(e.message);}finally{roomSaving=false;renderRoom();updateComposer();}
};
$('room-logout').onclick=async()=>{
  if($('room-logout').disabled)return;
  const target=selection.target;roomSaving=true;renderRoom();error(null);
  try{applyState(await api('/api/rooms/logout',{target}));}
  catch(e){error(e.message);}finally{roomSaving=false;renderRoom();updateComposer();}
};
function renderContactManager() {
  const online=backendOnline&&state.status==='connected';
  for(const id of ['new-contact-name','new-contact-key','new-contact-type','add-contact','refresh-contacts']) $(id).disabled=!online||contactSaving;
  const contacts=Object.entries(state.contacts).filter(([key,c])=>key.length===64&&!c.unknown)
    .sort((a,b)=>(a[1].adv_name||a[0]).localeCompare(b[1].adv_name||b[0]));
  $('managed-contact-count').textContent=contacts.length;
  const search=$('managed-contact-search').value.toLowerCase(), list=$('managed-contacts');
  list.replaceChildren();
  for(const [key,c] of contacts) {
    const name=c.adv_name||key.slice(0,16);
    if(!`${name} ${key}`.toLowerCase().includes(search))continue;
    const row=node('div','managed-channel'), details=node('span','discovery-details');
    details.append(node('strong','',name),node('small','',key),node('small','',{1:'Chat',2:'Repeater',3:'Roomserver',4:'Sensor'}[c.type]||'Typ unbekannt'));
    const actions=node('div','contact-actions');
    const isFavorite=Boolean(c.flags&1);
    const favorite=node('button','button compact contact-favorite',isFavorite?'★':'☆');
    favorite.type='button';favorite.disabled=!online||contactSaving;
    favorite.setAttribute('aria-label',`Favorit: ${name}`);
    favorite.setAttribute('aria-pressed',String(isFavorite));
    favorite.title=isFavorite?'Favoritenmarkierung entfernen':'Als Favorit markieren';
    favorite.onclick=()=>changeContact('/api/contacts/favorite',{target:key,favorite:!isFavorite},
      isFavorite?'Favoritenmarkierung entfernt.':'Kontakt als Favorit gespeichert.');
    const remove=node('button','button compact','Löschen');
    remove.type='button';remove.disabled=!online||contactSaving;
    remove.setAttribute('aria-label',`${name} vom Companion löschen`);
    remove.onclick=()=>changeContact('/api/contacts/remove',{target:key},'Kontakt gelöscht und bestätigt. Der Nachrichtenverlauf bleibt erhalten.');
    actions.append(favorite);
    if([1,2,3].includes(c.type)) {
      const routing=node('button','button compact',state.routes?.[key]?'MANUAL · Route':'AUTO · Route');
      routing.type='button';routing.onclick=()=>openRouteEditor(key);actions.append(routing);
    }
    actions.append(remove);row.append(details,actions);list.append(row);
  }
  if(!list.children.length)list.append(node('p','nav-empty',contacts.length?'Keine passenden Kontakte.':'Keine gespeicherten Kontakte vorhanden.'));
  renderContactAutoAdd();
}
async function changeContact(path, body, message) {
  if(contactSaving)return;
  contactSaving=true;renderContactManager();$('contact-feedback').textContent='Companion wird aktualisiert …';
  try {
    applyState(await api(path,body));
    if(path==='/api/contacts')$('add-contact-form').reset();
    $('contact-feedback').textContent=message;
  } catch(e) {$('contact-feedback').textContent=e.message;}
  finally {contactSaving=false;renderContactManager();}
}
$('managed-contact-search').oninput=renderContactManager;
$('refresh-contacts').onclick=()=>changeContact('/api/refresh',{},'Kontakte und Einstellungen vom Companion geladen.');
$('add-contact-form').onsubmit=e=>{
  e.preventDefault();if($('add-contact').disabled)return;
  const name=$('new-contact-name').value.trim();
  if(!name||encoder.encode(name).length>31){$('contact-feedback').textContent='Der Name muss 1–31 UTF-8-Bytes lang sein.';return;}
  changeContact('/api/contacts',{target:$('new-contact-key').value.trim(),name,type:Number($('new-contact-type').value)},
    'Kontakt im Companion gespeichert und bestätigt.');
};

function renderContactAutoAdd() {
  const config=state.contact_auto_add;
  const online=backendOnline&&state.status==='connected';
  const unavailable=!online||!config;
  for(const [name,id] of Object.entries(autoAddFields)) {
    const field=$(id);
    if(!autoAddDraft||!config) {
      if(name==='max_hops') field.value=config?.max_hops??'';
      else field.checked=Boolean(config?.[name]);
    }
    field.disabled=unavailable||autoAddSaving||(name==='max_hops'&&!config?.hop_limit_supported);
  }
  if(!config)autoAddDraft=null;
  $('auto-add-types').disabled=$('auto-add-all-types').checked;
  $('auto-add-hop-setting').hidden=!config?.hop_limit_supported;
  $('auto-add-no-hop-limit').hidden=!config||config.hop_limit_supported;
  $('auto-add-availability').textContent=online
    ? (config?'':'Einstellungen zur Kontaktübernahme sind auf diesem Companion aktuell nicht verfügbar.')
    : 'Zum Lesen und Speichern den Companion verbinden.';
  $('save-contact-auto-add').disabled=unavailable||autoAddSaving||!autoAddDraft;
}
$('contact-auto-add-form').oninput=()=>{
  autoAddDraft??=state.contact_auto_add;
  $('auto-add-feedback').textContent='';
  renderContactAutoAdd();
};
$('contact-auto-add-form').onsubmit=async e=>{
  e.preventDefault();
  if($('save-contact-auto-add').disabled)return;
  const updates={};
  for(const [name,id] of Object.entries(autoAddFields)) {
    const field=$(id);
    if(name==='max_hops'&&!state.contact_auto_add.hop_limit_supported)continue;
    const value=name==='max_hops'?(field.value===''?null:field.valueAsNumber):field.checked;
    if(value!==autoAddDraft[name])updates[name]=value;
  }
  if(!Object.keys(updates).length){autoAddDraft=null;renderContactAutoAdd();return;}
  autoAddSaving=true;renderContactAutoAdd();
  $('auto-add-feedback').textContent='Companion wird aktualisiert …';
  try {
    const result=await api('/api/contacts/auto-add',updates);
    autoAddDraft=null;applyState(result);
    $('auto-add-feedback').textContent='Einstellungen im Companion gespeichert und bestätigt.';
  } catch(e) {$('auto-add-feedback').textContent=e.message;}
  finally {autoAddSaving=false;renderContactAutoAdd();}
};

function renderChannelManager() {
  const online=backendOnline&&state.status==='connected';
  $('channel-capacity').textContent=`${state.channels.length} / ${state.device.max_channels??'—'} Plätze belegt`;
  $('new-channel-name').disabled=!online||channelSaving;
  $('add-channel').disabled=!online||channelSaving;
  $('managed-channels').replaceChildren(...state.channels.filter(c=>c.name.startsWith('#')).map(c=>{
    const row=node('div','managed-channel');
    const remove=node('button','button compact','Vom Companion entfernen');
    remove.type='button';remove.disabled=!online||channelSaving;
    remove.setAttribute('aria-label',`${c.name} vom Companion entfernen`);
    remove.onclick=()=>changeChannel('/api/channels/remove',{index:c.index,name:c.name});
    row.append(node('span','',c.name),remove);return row;
  }));
}
async function changeChannel(path, body) {
  channelSaving=true;renderChannelManager();updateComposer();$('channel-feedback').textContent='Companion wird aktualisiert …';
  try{
    applyState(await api(path,body));
    if(path==='/api/channels')$('new-channel-name').value='';
    $('channel-feedback').textContent=path==='/api/channels'?'Channel im Companion gespeichert.':'Channel vom Companion entfernt. Der bisherige Verlauf bleibt lokal archiviert.';
  }catch(e){$('channel-feedback').textContent=e.message;}
  finally{channelSaving=false;renderChannelManager();updateComposer();}
}
$('add-channel-form').onsubmit=e=>{e.preventDefault();if(!channelSaving)changeChannel('/api/channels',{name:$('new-channel-name').value});};
function renderMultiAcks() {
  const value=state.info.multi_acks;
  const supported=(state.device['fw ver']||0)>=7&&(value===0||value===1);
  $('multi-acks-current').textContent=supported?(value===1?'Aktiv':'Aus'):'Nicht verfügbar';
  if(!multiAcksDirty) $('multi-acks-enabled').checked=supported&&value===1;
  for(const id of ['multi-acks-enabled','multi-acks-save']) $(id).disabled=!backendOnline||state.status!=='connected'||!supported||multiAcksSaving;
}
$('multi-acks-enabled').onchange=()=>{multiAcksDirty=true;$('multi-acks-feedback').textContent='';};
$('multi-acks-form').onsubmit=async e=>{
  e.preventDefault();if($('multi-acks-save').disabled)return;
  multiAcksSaving=true;renderMultiAcks();$('multi-acks-feedback').textContent='Wird gespeichert …';
  try{
    const result=await api('/api/multi-acks',{enabled:$('multi-acks-enabled').checked});
    multiAcksDirty=false;applyState(result);$('multi-acks-feedback').textContent='Im Companion gespeichert und bestätigt.';
  }catch(e){$('multi-acks-feedback').textContent=e.message;}
  finally{multiAcksSaving=false;renderMultiAcks();}
};
function renderPathHash() {
  const mode=state.device.path_hash_mode, supported=Number.isInteger(mode)&&mode>=0&&mode<=2;
  $('path-hash-current').textContent=supported?`${mode+1} Byte`:'Nicht verfügbar';
  if(!pathHashDirty) $('path-hash-bytes').value=supported?String(mode+1):'';
  for(const id of ['path-hash-bytes','path-hash-save']) $(id).disabled=!backendOnline||state.status!=='connected'||!supported||pathHashSaving;
}
$('path-hash-bytes').onchange=()=>{pathHashDirty=true;$('path-hash-feedback').textContent='';};
$('path-hash-form').onsubmit=async e=>{
  e.preventDefault();
  pathHashSaving=true;$('path-hash-feedback').textContent='Wird gespeichert …';renderPathHash();
  try {
    const result=await api('/api/path-hash',{bytes:Number($('path-hash-bytes').value)});
    pathHashDirty=false;applyState(result);$('path-hash-feedback').textContent='Im Companion gespeichert und bestätigt.';
  } catch(e) {$('path-hash-feedback').textContent=e.message;}
  finally {pathHashSaving=false;renderPathHash();}
};

function scopeLabel(scope) {return scope === '*' ? 'Ohne Scope' : scope || 'Companion-Standard';}
function renderKnownScopes() {
  const names=state.scopes?.known||[], list=$('known-scope-list');
  const signature=JSON.stringify(names);
  if(list.dataset.names!==signature){
    list.dataset.names=signature;
    list.replaceChildren(...names.map(name=>{
      const row=node('div','managed-channel');
      const remove=node('button','button compact','Entfernen');
      remove.type='button';
      remove.setAttribute('aria-label',`${name} aus der Scope-Liste entfernen`);
      remove.onclick=()=>changeKnownScope(name,'remove');
      row.append(node('span','',name),remove);
      return row;
    }));
    $('channel-scope-options').replaceChildren(...names.map(name=>{
      const option=node('option');
      option.value=name;
      return option;
    }));
  }
  const disabled=!backendOnline||knownScopeSaving;
  $('known-scope-name').disabled=disabled;
  $('known-scope-add').disabled=disabled;
  for(const button of list.querySelectorAll('button'))button.disabled=disabled;
}
async function changeKnownScope(name, action) {
  if(knownScopeSaving)return;
  const feedback=$('known-scope-feedback');
  knownScopeSaving=true;renderKnownScopes();
  feedback.textContent='';
  try{
    applyState(await api('/api/scopes/known',{name,action}));
    if(action==='add')$('known-scope-name').value='';
    feedback.textContent=action==='add'?'Scope gespeichert.':'Scope aus der Liste entfernt.';
  }catch(e){feedback.textContent=e.message;}
  finally{knownScopeSaving=false;renderKnownScopes();}
}
$('known-scope-form').onsubmit=e=>{
  e.preventDefault();
  changeKnownScope($('known-scope-name').value,'add');
};
function renderScopes() {
  const scopes=state.scopes||{}, online=backendOnline&&state.status==='connected';
  $('default-scope-current').textContent=scopes.supported?(scopes.default||'Ohne Scope'):'Nicht verfügbar';
  if(!defaultScopeDirty) $('default-scope-input').value=scopes.default||'';
  for(const id of ['default-scope-input','default-scope-save','default-scope-clear']) $(id).disabled=!online||!scopes.supported||scopeSaving;
  const nextChannel=selection?.kind==='channel'?selection.target:'';
  if(scopeChannel!==nextChannel) {scopeChannel=nextChannel;channelScopeDirty=false;}
  const channel=scopeChannel!=='';
  $('channel-scope-form').hidden=!channel;
  if(channel){
    const scope=scopes.channels?.[scopeChannel]||'';
    $('channel-scope-current').textContent=`Aktiv: ${scopeLabel(scope)}`;
    if(!channelScopeDirty){$('channel-scope-mode').value=scope==='*'?'unscoped':scope?'region':'default';$('channel-scope-input').value=scope==='*'?'':scope;}
  }
  $('channel-scope-input').hidden=$('channel-scope-mode').value!=='region';
  $('channel-scope-input').required=$('channel-scope-mode').value==='region';
  for(const id of ['channel-scope-mode','channel-scope-input','channel-scope-save']) $(id).disabled=!online||!channel||scopeSaving||(state.device['fw ver']||0)<8;
  $('channel-scope-mode').querySelector('[value=unscoped]').disabled=(state.device['fw ver']||0)<12;
  updateComposer();
}
async function saveScope(channel, scope) {
  const feedback=channel===null?'default-scope-feedback':'channel-scope-feedback';
  scopeSaving=true;$(feedback).textContent='Wird gespeichert …';renderScopes();
  try{
    const result=await api('/api/scopes',{channel,scope});
    if(channel===null)defaultScopeDirty=false;
    else if(scopeChannel===channel)channelScopeDirty=false;
    applyState(result);if(channel===null||scopeChannel===channel)$(feedback).textContent='Gespeichert.';
  }catch(e){if(channel===null||scopeChannel===channel)$(feedback).textContent=e.message;}
  finally{scopeSaving=false;renderScopes();}
}
$('default-scope-input').oninput=()=>{defaultScopeDirty=true;$('default-scope-feedback').textContent='';};
$('default-scope-form').onsubmit=e=>{e.preventDefault();saveScope(null,$('default-scope-input').value);};
$('default-scope-clear').onclick=()=>saveScope(null,'');
$('channel-scope-mode').onchange=()=>{channelScopeDirty=true;$('channel-scope-feedback').textContent='';renderScopes();};
$('channel-scope-input').oninput=()=>{channelScopeDirty=true;$('channel-scope-feedback').textContent='';};
$('channel-scope-form').onsubmit=e=>{e.preventDefault();if(scopeChannel==='')return;const mode=$('channel-scope-mode').value;saveScope(scopeChannel,mode==='unscoped'?'*':mode==='region'?$('channel-scope-input').value:'');};
function renderLastHops() {
  const now=Date.now()/1000;
  const entries=Object.entries(state.last_hops).filter(([,entry])=>entry.time>now-300&&entry.time<=now);
  state.last_hops=Object.fromEntries(entries);
  entries.sort(([a,x],[b,y])=>{
    const xValid=Number.isFinite(x.snr), yValid=Number.isFinite(y.snr);
    return (yValid-xValid)||(xValid&&yValid?y.snr-x.snr:0)||a.localeCompare(b);
  });
  $('last-hops').replaceChildren(...entries.map(([hash,entry])=>{
    const row=node('tr');
    row.append(node('td','',hopName(hash)),node('td','',Number.isFinite(entry.snr)?entry.snr:'—'),node('td','',Number.isFinite(entry.rssi)?entry.rssi:'—'),node('td','',new Date(entry.time*1000).toLocaleTimeString('de-DE')));
    return row;
  }));
  $('last-hops-empty').hidden=entries.length>0;
}
setInterval(renderLastHops,1000);

function renderEvents() {
  const filter=$('event-filter').value;
  const events=(paused?pausedEvents:state.events).filter(e=>e.type==='AUTH_LOGIN'?(filter==='all'||filter==='auth'):e.type==='RX_LOG_DATA'&&(filter==='all'||String(e.payload?.payload_type)===filter));
  const groups=groupPackets(events);
  $('event-count').textContent=groups.length;
  $('events-empty').hidden=groups.length>0;
  const expandedRaw=new Set([...$('events').children].filter(row=>row.querySelector('.packet-raw[open]')).map(row=>row.dataset.group));
  $('events').replaceChildren(...groups.map(group=>{
    const e=group.events[0],p=e.payload||{},row=node('tr');
    const description=describePacket(e);
    const values=[new Date(e.time*1000).toLocaleTimeString('de-DE'), `${description.type}${group.events.length>1?` · ${group.events.length}×`:''}`, null, packetLastHop(e), p.rssi??p.RSSI??'—', p.snr??p.SNR??'—'];
    values.forEach((value,index)=>{
      const cell=node('td',index===2?'event-description':'',index===2?undefined:value);
      if(index===2) {
        row.dataset.group=group.key??JSON.stringify(e);
        const details=packetDetails(group.events);
        details.querySelector('.packet-raw').open=expandedRaw.has(row.dataset.group);
        cell.append(details);
      }
      else cell.title=index===3?(value==='—'?'Last Hop nicht bestimmbar':value==='Direkt'?'Direkt empfangen · kein Repeater im Pfad':`Letzter Hop im Empfangspfad: ${value}`):String(value);
      row.append(cell);
    });
    return row;
  }));
}

function rememberDraft() {if(selection) drafts.set(keyFor(selection),$('message-text').value);}
function showConversationList(open) {
  $('terminal').classList.toggle('conversations-open',open);
  showEmojiPicker(false);
  if(!open)requestAnimationFrame(markVisibleRead);
}
$('conversation-back').onclick=()=>{
  showConversationList(true);
  $('conversation-return').focus();
};
$('conversation-return').onclick=()=>{
  showConversationList(false);
  $('conversation-back').focus();
};
$('chat-options-toggle').onclick=()=>{
  const open=$('terminal').classList.toggle('chat-options-open');
  $('chat-options-toggle').setAttribute('aria-expanded',String(open));
};
function updateViewportHeight() {
  if(!window.visualViewport||window.visualViewport.scale===1)
    document.documentElement.style.setProperty('--app-height',`${window.visualViewport?.height||window.innerHeight}px`);
  updateComposer();
}
window.visualViewport?.addEventListener('resize',updateViewportHeight);
window.addEventListener('resize',updateViewportHeight);
updateViewportHeight();
let chatKeyRequest=0;
async function updateChatKey() {
  const current=selection,request=++chatKeyRequest,field=$('chat-key');
  if(!current) {field.textContent='';return;}
  const label=current.kind==='channel'?'Channel Key':'Public Key';
  field.textContent=`${label}: Nicht verfügbar`;
  if(current.kind!=='channel') {
    const key=state.contacts[current.target]?.public_key||current.target;
    if(/^[0-9a-f]{64}$/i.test(key))field.textContent=`${label}: ${key.toUpperCase()}`;
    return;
  }
  field.textContent=`${label}: Wird geladen …`;
  try {
    const result=await api(`/api/channels/${encodeURIComponent(current.target)}/key`);
    if(request!==chatKeyRequest||selection!==current)return;
    field.textContent=`${label}: ${result.name===current.name&&typeof result.key==='string'&&/^[0-9a-f]{32}$/i.test(result.key)?result.key.toUpperCase():'Nicht verfügbar'}`;
  } catch {
    if(request===chatKeyRequest&&selection===current)field.textContent=`${label}: Nicht verfügbar`;
  }
}
async function openChat(s) {
  rememberDraft();selection=s;$('conversation-kind').value=s.kind;historyVersion++;messageRows=[];olderAvailable=false;
  showConversationList(false);
  $('terminal').classList.remove('chat-options-open');
  $('chat-options-toggle').setAttribute('aria-expanded','false');
  $('chat-options-toggle').hidden=!['channel','room'].includes(s.kind);
  $('chat-options-toggle').textContent=s.kind==='room'?'Anmeldung':'Scope';
  saveTerminalSettings({opened:{[navigationKey(s)]:Date.now()}});
  $('channel-scope-feedback').textContent='';renderScopes();
  $('room-password').value='';renderRoom();
  showTab('terminal');
  $('chat-title').textContent=s.name;
  updateChatKey();
  renderRouteDiagnostics();
  $('chat-icon').textContent=s.kind==='channel'?'#':s.name.slice(0,2).toUpperCase();
  $('chat-subtitle').textContent=s.kind==='channel'?'Channel · Nachrichten über dein Mesh':s.unknown?'Unbekannter Absender · zum Antworten zuerst im Companion speichern':(s.kind==='room'?'Roomserver':'Direktnachricht');
  $('message-text').value=drafts.get(keyFor(s))||'';
  $('messages').replaceChildren(node('p','nav-empty','Nachrichten werden geladen …'));
  renderNav();updateComposer();await loadMessages();
}
function messagePathLabel(message) {
  if(message.direction!=='in') {
    if(!message.tx_route)return 'Pfad: nicht übermittelt';
    return `${message.tx_mode||'AUTO'} · ${message.tx_route.toUpperCase()} · Versuch ${message.tx_attempt}`;
  }
  const reception=message.reception;
  if(reception?.routing==='direct')return 'Pfad: nicht übermittelt (Direct-Routing)';
  if(reception?.routing!=='flood'||!Number.isInteger(reception.hops)||reception.hops<0||reception.hops>63)return 'Pfad: nicht verfügbar';
  const hops=`${reception.hops} ${reception.hops===1?'Hop':'Hops'}`;
  if(reception.hops===0)return `Pfad: direkt empfangen · ${hops}`;
  const path=reception.path;
  if(Array.isArray(path)&&path.length===reception.hops&&path.every(hash=>typeof hash==='string'&&/^(?:[0-9a-f]{2}){1,3}$/i.test(hash))) {
    return `Pfad: ${path.map(hash=>hopName(hash.toLowerCase())).join(' → ')} → Du · ${hops}`;
  }
  return `Pfad: ${hops} · Knotenfolge nicht übermittelt`;
}

async function loadMessages(before=null) {
  if(!selection)return;
  const current=keyFor(selection),version=++historyVersion;
  try {
    const items=await api(`/api/messages?kind=${selection.kind}&target=${encodeURIComponent(selection.target)}${before?`&before=${before}`:''}`);
    if(version!==historyVersion||keyFor(selection)!==current)return;
    const list=$('messages'), nearBottom=list.scrollHeight-list.scrollTop-list.clientHeight<120;
    const firstLoad=messageRows.length===0, oldHeight=list.scrollHeight, oldTop=list.scrollTop;
    if(firstLoad||before) olderAvailable=items.length===100;
    const merged=new Map(messageRows.map(m=>[m.id,m]));
    for(const item of items) merged.set(item.id,item);
    messageRows=[...merged.values()].sort((a,b)=>a.id-b.id);
    const openReceipts=new Set([...list.querySelectorAll('.message-receipts[open]')].map(el=>el.dataset.messageId));
    list.replaceChildren();
    const fragment=document.createDocumentFragment();
    if(olderAvailable){const older=node('button','button load-older','Ältere Nachrichten laden');older.onclick=()=>loadMessages(messageRows[0].id);fragment.append(older);}
    if(!messageRows.length){const empty=node('div','empty-state');empty.append(node('p','','Noch keine Nachrichten.'));fragment.append(empty);}
    for(const message of messageRows) {
      const wrap=node('article',`message ${message.direction}`);
      const labels={received:'Empfangen',sent:selection.kind==='dm'?'An Companion übergeben · unbestätigt':'An Companion übergeben',delivered:'Zugestellt ✓',sending:'Warte auf Bestätigung',unconfirmed:'ACK-Timeout · Versuche ausgeschöpft',interrupted:'Unbestätigt · Sendeversuche abgebrochen'};
      if(selection.kind==='room')labels.delivered='Vom Roomserver angenommen ✓';
      if(message.direction==='out'&&selection.kind==='channel'&&message.repeater_count>0) labels.sent=`von ${message.repeater_count} ${message.repeater_count===1?'Repeater':'Repeatern'} empfangen`;
      const sender=message.direction==='out'?'Du':selection.kind==='room'?roomAuthor(message.sender_key):selection.kind==='dm'?contactName(message.target):selection.name;
      const bubble=node('div','bubble');
      const senderEnd=selection.kind==='channel'&&message.direction==='in'?message.text.indexOf(': '):-1;
      if(senderEnd>0) {
        const nickname=message.text.slice(0,senderEnd);
        const author=node('button','message-sender',nickname);
        author.type='button';
        author.title=`@[${nickname}] einfügen`;
        author.onclick=()=>{
          const input=$('message-text'),start=input.selectionStart,end=input.selectionEnd;
          const prefix=start>0&&!/\s/.test(input.value[start-1])?' ':'';
          const suffix=end===input.value.length||!/\s/.test(input.value[end])?' ':'';
          input.setRangeText(`${prefix}@[${nickname}]${suffix}`,start,end,'end');
          rememberDraft();updateComposer();input.focus();
        };
        bubble.append(author,document.createTextNode(message.text.slice(senderEnd)));
      } else bubble.textContent=message.text;
      wrap.append(bubble);
      const meta=node('div','message-meta',`${sender} · ${new Date(message.timestamp*1000).toLocaleString('de-DE',{dateStyle:'short',timeStyle:'short'})} · ${labels[message.status]||message.status}`);
      if(message.direction==='out'&&selection.kind==='channel'&&message.status==='sent'&&message.repeater_hashes?.length) {
        meta.textContent=`${sender} · ${new Date(message.timestamp*1000).toLocaleString('de-DE',{dateStyle:'short',timeStyle:'short'})} · `;
        const receipts=node('details','message-receipts');
        receipts.dataset.messageId=String(message.id);
        receipts.open=openReceipts.has(String(message.id));
        receipts.append(node('summary','',labels.sent),node('div','repeater-hashes',`Hashes: ${message.repeater_hashes.join(', ')}`));
        meta.append(receipts);
      }
      if(message.repeater_count>0) meta.title='Anhand zurückgehörter Weiterleitungen: unterschiedliche letzte Hop-Hashes, keine vollständige Empfangsbestätigung. Hash-Kollisionen können die Anzahl verringern.';
      wrap.append(meta);
      if(message.tx_path) {
        const route=node('details','message-path');
        route.append(node('summary','',messagePathLabel(message)),node('p','',`Vor Versand zurückgelesen: ${JSON.parse(message.tx_path).join(' → ')} · Tatsächlich gesendete Hopfolge nicht übermittelt.`));
        wrap.append(route);
      } else wrap.append(node('div','message-path',messagePathLabel(message)));
      if(message.direction==='in'&&selection.kind==='channel'&&message.reception?.scope) {
        wrap.append(node('div','message-scope',`Scope: ${receivedScopeLabel(message.reception.scope)}`));
      }
      fragment.append(wrap);
    }
    list.append(fragment);
    if(before) list.scrollTop=oldTop+list.scrollHeight-oldHeight;
    else list.scrollTop=nearBottom||firstLoad?list.scrollHeight:oldTop;
    markVisibleRead();
  } catch(e){error(e.message);}
}
function updateComposer() {
  const length=encoder.encode($('message-text').value.trim()).length;
  const limit=selection?.kind==='room'?150:selection?.kind==='channel'&&state.info.name?Math.max(0,160-encoder.encode(`${state.info.name}: `).length):160;
  $('message-counter').textContent=`${length} / ${limit} Bytes`;
  $('message-counter').classList.toggle('danger',length>limit);
  const roomBlocked=selection?.kind==='room'&&(!state.rooms?.[selection.target]?.can_post||state.rooms?.[selection.target]?.pending_send||roomSaving);
  $('send').disabled=sending||scopeSaving||channelSaving||roomBlocked||!backendOnline||state.status!=='connected'||!selection||selection.unknown||length===0||length>limit;
  $('send').textContent=sending?'Wird gesendet …':window.matchMedia('(max-width:700px)').matches?'Senden ↗':'Nachricht senden ↗';
}
function showEmojiPicker(open) {
  $('emoji-picker').hidden=!open;
  $('emoji-toggle').setAttribute('aria-expanded',String(open));
}
/*
UNICODE LICENSE V3

COPYRIGHT AND PERMISSION NOTICE

Copyright © 1991-2026 Unicode, Inc.

NOTICE TO USER: Carefully read the following legal agreement. BY
DOWNLOADING, INSTALLING, COPYING OR OTHERWISE USING DATA FILES, AND/OR
SOFTWARE, YOU UNEQUIVOCALLY ACCEPT, AND AGREE TO BE BOUND BY, ALL OF THE
TERMS AND CONDITIONS OF THIS AGREEMENT. IF YOU DO NOT AGREE, DO NOT
DOWNLOAD, INSTALL, COPY, DISTRIBUTE OR USE THE DATA FILES OR SOFTWARE.

Permission is hereby granted, free of charge, to any person obtaining a
copy of data files and any associated documentation (the "Data Files") or
software and any associated documentation (the "Software") to deal in the
Data Files or Software without restriction, including without limitation
the rights to use, copy, modify, merge, publish, distribute, and/or sell
copies of the Data Files or Software, and to permit persons to whom the
Data Files or Software are furnished to do so, provided that either (a)
this copyright and permission notice appear with all copies of the Data
Files or Software, or (b) this copyright and permission notice appear in
associated Documentation.

THE DATA FILES AND SOFTWARE ARE PROVIDED "AS IS", WITHOUT WARRANTY OF ANY
KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT OF
THIRD PARTY RIGHTS.

IN NO EVENT SHALL THE COPYRIGHT HOLDER OR HOLDERS INCLUDED IN THIS NOTICE
BE LIABLE FOR ANY CLAIM, OR ANY SPECIAL INDIRECT OR CONSEQUENTIAL DAMAGES,
OR ANY DAMAGES WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS,
WHETHER IN AN ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION,
ARISING OUT OF OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THE DATA
FILES OR SOFTWARE.

Except as contained in this notice, the name of a copyright holder shall
not be used in advertising or otherwise to promote the sale, use or other
dealings in these Data Files or Software without prior written
authorization of the copyright holder.
*/
// Unicode Emoji 17.0 Food & Drink, plus mushroom and shellfish emojis.
// German labels: CLDR 48. Sources and license: docs/emoji-data.md.
const foodEmojis = [
  ["🍇", "Trauben"],
  ["🍈", "Honigmelone"],
  ["🍉", "Wassermelone"],
  ["🍊", "Mandarine"],
  ["🍋", "Zitrone"],
  ["🍋‍🟩", "Limette"],
  ["🍌", "Banane"],
  ["🍍", "Ananas"],
  ["🥭", "Mango"],
  ["🍎", "roter Apfel"],
  ["🍏", "grüner Apfel"],
  ["🍐", "Birne"],
  ["🍑", "Pfirsich"],
  ["🍒", "Kirschen"],
  ["🍓", "Erdbeere"],
  ["🫐", "Blaubeeren"],
  ["🥝", "Kiwi"],
  ["🍅", "Tomate"],
  ["🫒", "Olive"],
  ["🥥", "Kokosnuss"],
  ["🥑", "Avocado"],
  ["🍆", "Aubergine"],
  ["🥔", "Kartoffel"],
  ["🥕", "Karotte"],
  ["🌽", "Maiskolben"],
  ["🌶️", "Peperoni"],
  ["🫑", "Paprika"],
  ["🥒", "Gurke"],
  ["🥬", "Blattgemüse"],
  ["🥦", "Brokkoli"],
  ["🧄", "Knoblauch"],
  ["🧅", "Zwiebel"],
  ["🥜", "Erdnuss"],
  ["🫘", "Bohnen"],
  ["🌰", "Kastanie"],
  ["🫚", "Ingwer"],
  ["🫛", "Erbsenschote"],
  ["🍄‍🟫", "brauner Pilz"],
  ["🫜", "Wurzelgemüse"],
  ["🍞", "Brot"],
  ["🥐", "Croissant"],
  ["🥖", "Baguette"],
  ["🫓", "Fladenbrot"],
  ["🥨", "Brezel"],
  ["🥯", "Bagel"],
  ["🥞", "Pfannkuchen"],
  ["🧇", "Waffel"],
  ["🧀", "Käsestück"],
  ["🍖", "Fleischhachse"],
  ["🍗", "Hähnchenschenkel"],
  ["🥩", "Fleischstück"],
  ["🥓", "Bacon"],
  ["🍔", "Hamburger"],
  ["🍟", "Pommes frites"],
  ["🍕", "Pizza"],
  ["🌭", "Hotdog"],
  ["🥪", "Sandwich"],
  ["🌮", "Taco"],
  ["🌯", "Burrito"],
  ["🫔", "Tamale"],
  ["🥙", "Döner"],
  ["🧆", "Falafel"],
  ["🥚", "Ei"],
  ["🍳", "Spiegelei in Bratpfanne"],
  ["🥘", "Pfannengericht"],
  ["🍲", "Topf mit Essen"],
  ["🫕", "Fondue"],
  ["🥣", "Schüssel mit Löffel"],
  ["🥗", "Salat"],
  ["🍿", "Popcorn"],
  ["🧈", "Butter"],
  ["🧂", "Salz"],
  ["🥫", "Konserve"],
  ["🍱", "Bento-Box"],
  ["🍘", "Reiscracker"],
  ["🍙", "Reisbällchen"],
  ["🍚", "Reis in Schüssel"],
  ["🍛", "Reis mit Curry"],
  ["🍜", "Schüssel und Essstäbchen"],
  ["🍝", "Spaghetti"],
  ["🍠", "geröstete Süßkartoffel"],
  ["🍢", "Oden"],
  ["🍣", "Sushi"],
  ["🍤", "frittierte Garnele"],
  ["🍥", "Fischfrikadelle"],
  ["🥮", "Mondkuchen"],
  ["🍡", "Dango"],
  ["🥟", "Teigtasche"],
  ["🥠", "Glückskeks"],
  ["🥡", "Takeaway-Schachtel"],
  ["🍦", "Softeis"],
  ["🍧", "Wassereis"],
  ["🍨", "Eiscreme"],
  ["🍩", "Donut"],
  ["🍪", "Keks"],
  ["🎂", "Geburtstagskuchen"],
  ["🍰", "Torte"],
  ["🧁", "Cupcake"],
  ["🥧", "Kuchen"],
  ["🍫", "Schokoladentafel"],
  ["🍬", "Bonbon"],
  ["🍭", "Lutscher"],
  ["🍮", "Pudding"],
  ["🍯", "Honigtopf"],
  ["🍼", "Babyflasche"],
  ["🥛", "Glas Milch"],
  ["☕", "Heißgetränk"],
  ["🫖", "Teekanne"],
  ["🍵", "Teetasse ohne Henkel"],
  ["🍶", "Sake-Flasche mit Tasse"],
  ["🍾", "Flasche mit knallendem Korken"],
  ["🍷", "Weinglas"],
  ["🍸", "Cocktailglas"],
  ["🍹", "Cocktail"],
  ["🍺", "Bierkrug"],
  ["🍻", "Bierkrüge"],
  ["🥂", "Sektgläser"],
  ["🥃", "Trinkglas"],
  ["🫗", "Flüssigkeit ausgießen"],
  ["🥤", "Becher mit Strohhalm"],
  ["🧋", "Bubble Tea"],
  ["🧃", "Trinkpäckchen"],
  ["🧉", "Mate-Tee"],
  ["🧊", "Eiswürfel"],
  ["🥢", "Essstäbchen"],
  ["🍽️", "Teller mit Messer und Gabel"],
  ["🍴", "Messer und Gabel"],
  ["🥄", "Löffel"],
  ["🔪", "Küchenmesser"],
  ["🫙", "Einmachglas"],
  ["🏺", "Amphore"],
  ["🍄", "Fliegenpilz"],
  ["🦀", "Krebs"],
  ["🦞", "Hummer"],
  ["🦐", "Garnele"],
  ["🦑", "Tintenfisch"],
  ["🦪", "Auster"]
];
for(const [emoji,label] of [
  ['😀','Grinsen'],['😊','Lächeln'],['😂','Lachen'],['😉','Zwinkern'],
  ['😎','Sonnenbrille'],['🤔','Nachdenken'],['😅','Erleichtert'],['😢','Traurig'],
  ['👍','Daumen hoch'],['👎','Daumen runter'],['👋','Winken'],['🙏','Danke'],
  ['👌','Okay'],['💪','Stark'],['🎉','Feiern'],['❤️','Herz'],
  ['✅','Bestätigt'],['❌','Nein'],['⚠️','Warnung'],['❓','Frage'],
  ['📡','Antenne'],['📻','Radio'],['🔋','Batterie'],['📍','Standort'],
  ...foodEmojis
]) {
  const button=node('button','emoji-choice',emoji);
  button.type='button';button.title=label;button.setAttribute('aria-label',`${label} ${emoji}`);
  button.onclick=()=>{
    const input=$('message-text');
    input.setRangeText(emoji,input.selectionStart,input.selectionEnd,'end');
    rememberDraft();updateComposer();showEmojiPicker(false);input.focus();
  };
  $('emoji-picker').append(button);
}
$('emoji-toggle').onclick=()=>{
  const open=$('emoji-picker').hidden;
  showEmojiPicker(open);
  if(open)$('emoji-picker').querySelector('button').focus();
};
$('composer').addEventListener('keydown',event=>{
  if(event.key==='Escape'&&!$('emoji-picker').hidden) {
    event.preventDefault();showEmojiPicker(false);$('emoji-toggle').focus();
  }
});
document.addEventListener('click',event=>{if(!$('composer').contains(event.target))showEmojiPicker(false);});
$('event-filter').onchange=renderEvents;
$('pause').onclick=()=>{paused=!paused;if(paused)pausedEvents=state.events.slice();$('pause').textContent=paused?'Fortsetzen':'Pausieren';if(!paused)renderEvents();};
$('connect').onclick=async()=>{try{$('connect').disabled=true;await api('/api/connect',{});}catch(e){error(e.message);updateConnection();}};
$('refresh').onclick=async()=>{try{$('refresh').disabled=true;applyState(await api('/api/refresh',{}));}catch(e){error(e.message);}finally{updateConnection();}};
$('message-text').oninput=()=>{rememberDraft();updateComposer();};
$('message-text').onkeydown=e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();if(!$('send').disabled)$('composer').requestSubmit();}};
$('composer').onsubmit=async e=>{
  e.preventDefault();if($('send').disabled)return;
  const sentSelection={...selection},text=$('message-text').value;
  sending=true;updateComposer();error(null);
  try {await api('/api/messages',{kind:sentSelection.kind,target:sentSelection.target,text});drafts.delete(keyFor(sentSelection));if(keyFor(selection)===keyFor(sentSelection)&&$('message-text').value===text){$('message-text').value='';await loadMessages();}}
  catch(e){error(e.message);}finally{sending=false;updateComposer();}
};
const stream=new EventSource('/api/events');
stream.addEventListener('open',loadTerminalSettings);
stream.addEventListener('terminal-settings',e=>{
  if(JSON.parse(e.data).revision>(savedTerminalSettings?.revision??-1))loadTerminalSettings();
});
stream.addEventListener('state',e=>{const wasOnline=backendOnline;applyState(JSON.parse(e.data));if(selection&&!wasOnline)loadMessages();});
stream.addEventListener('radio',e=>{
  const event=JSON.parse(e.data), hash=packetLastHop(event), p=event.payload||{};
  if(/^(?:[0-9a-f]{2}){1,3}$/.test(hash)&&Number.isFinite(event.time)&&(!state.last_hops[hash]||event.time>=state.last_hops[hash].time)) {
    state.last_hops[hash]={time:event.time,snr:p.snr??p.SNR,rssi:p.rssi??p.RSSI};
  }
  renderLastHops();
  renderRouteDiagnostics();
  state.events.push(event);state.events=state.events.slice(-300);if(!paused)renderEvents();
});
stream.addEventListener('message',e=>{
  const data=JSON.parse(e.data||'{}');
  if(data.conversations)state.conversations=data.conversations;
  renderNav();if(selection)loadMessages();
});
stream.onerror=()=>{backendOnline=false;connectionError=true;updateConnection();error('Der Webserver ist nicht erreichbar. Die Verbindung wird automatisch wiederhergestellt.');};
showTab('terminal');renderNav();updateConnection();

function renderCliReference() {
  if(!$('cli-reference').open)return;
  const role=state.contacts[$('repeater-target').value]?.type;
  const query=$('cli-command-search').value.trim().toLocaleLowerCase('de');
  const list=$('cli-command-list'), filter=JSON.stringify([role,query]);
  if(list.dataset.filter===filter)return;
  list.dataset.filter=filter;
  const entries=meshcoreCliCommands.filter(entry=>
    (!role||!entry.role||entry.role===role)&&
    `${entry.commands.map(command=>command.syntax).join(' ')} ${entry.description}`.toLocaleLowerCase('de').includes(query));
  list.replaceChildren(...entries.map(entry=>{
    const row=node('tr'), syntax=node('td'), description=node('td','',entry.description);
    for(const command of entry.commands) {
      const line=node('div');
      line.append(node('code','',command.syntax));
      if(command.serial)line.append(node('span','cli-command-note','Nur Serial'));
      syntax.append(line);
    }
    if(entry.role)description.append(node('span','cli-command-note',entry.role===2?'Nur Repeater':'Nur Roomserver'));
    row.append(syntax,description);return row;
  }));
  $('cli-command-empty').hidden=entries.length>0;
}
$('cli-reference').ontoggle=renderCliReference;
$('cli-command-search').oninput=renderCliReference;

function renderRepeater() {
  const select=$('repeater-target'), previous=select.value;
  const entries=Object.entries(state.contacts).filter(([,c])=>[2,3].includes(c.type)&&!c.unknown)
    .sort(([keyA,a],[keyB,b])=>(a.adv_name||keyA).localeCompare(b.adv_name||keyB,'de',{sensitivity:'base'})||keyA.localeCompare(keyB));
  const choices=JSON.stringify(entries.map(([key,c])=>[key,c.adv_name||key]));
  // Replacing native options dismisses an open dropdown, even with identical data.
  if(select.dataset.choices!==choices) {
    select.replaceChildren(...entries.map(([key,c])=>{const option=node('option','',c.adv_name||key);option.value=key;return option;}));
    if(!entries.length)select.append(node('option','','Keine gespeicherten Repeater / Roomserver'));
    if(entries.some(([key])=>key===previous))select.value=previous;
    select.dataset.choices=choices;
    if(previous!==select.value) {$('repeater-password').value='';$('repeater-command').value='';$('repeater-feedback').textContent='';}
  }
  renderCliReference();
  renderRouteDiagnostics();
  const session=state.repeaters?.[select.value], status=session?.status||'disconnected';
  repeaterCommandHistory.sync();
  const blocked=!backendOnline||state.status!=='connected'||!entries.length||repeaterBusy||status==='logging_in';
  select.disabled=repeaterBusy;
  $('repeater-password').disabled=blocked;
  $('repeater-login').disabled=blocked;
  $('repeater-logout').disabled=blocked||status!=='logged_in';
  $('repeater-command').disabled=blocked||status!=='logged_in';
  $('repeater-send').disabled=blocked||status!=='logged_in'||!$('repeater-command').value.trim()||encoder.encode($('repeater-command').value).length>160;
  $('repeater-status').textContent={disconnected:'Nicht angemeldet',logging_in:'Anmeldung läuft …',logged_in:'Angemeldet',failed:'Anmeldung fehlgeschlagen',timeout:'Keine Anmeldebestätigung'}[status]||status;
  const transcript=(session?.replies||[]).map(reply=>`${new Date(reply.time*1000).toLocaleTimeString('de-DE')}  ${reply.text}`).join('\n');
  const output=$('repeater-replies');
  if(output.textContent!==(transcript||'Noch keine CLI-Antwort empfangen.')) {output.textContent=transcript||'Noch keine CLI-Antwort empfangen.';output.scrollTop=output.scrollHeight;}
}
async function repeaterAction(action) {
  const target=$('repeater-target').value;
  const value=action==='login'?$('repeater-password').value:action==='command'?$('repeater-command').value:'';
  if(action==='command')repeaterCommandHistory.remember(value);
  $('repeater-password').value='';repeaterBusy=true;renderRepeater();$('repeater-feedback').textContent='';
  try {
    applyState(await api('/api/repeaters',{target,action,value}));
    if(action==='command') {$('repeater-command').value='';$('repeater-feedback').textContent='An Companion übergeben · Ausführung noch nicht bestätigt. Antworten erscheinen unten.';}
  } catch(e) {$('repeater-feedback').textContent=e.message;}
  finally {repeaterBusy=false;renderRepeater();}
}
$('repeater-target').onchange=()=>{$('repeater-password').value='';$('repeater-command').value='';$('repeater-feedback').textContent='';renderRepeater();};
$('repeater-command').oninput=renderRepeater;
$('repeater-login-form').onsubmit=e=>{e.preventDefault();if(!$('repeater-login').disabled)repeaterAction('login');};
$('repeater-command-form').onsubmit=e=>{e.preventDefault();if(!$('repeater-send').disabled)repeaterAction('command');};
$('repeater-logout').onclick=()=>repeaterAction('logout');

function showTab(tab) {
  activeTab=tab;
  for(const name of ['terminal','monitor','device','mesh']) {
    const selected=name===tab, button=$(name+'-nav');
    $(name).hidden=!selected;
    button.setAttribute('aria-selected',String(selected));
    button.tabIndex=selected?0:-1;
  }
  $('chat').hidden=!selection;
  $('terminal-empty').hidden=!!selection;
  if(tab==='terminal')requestAnimationFrame(markVisibleRead);
}
for(const [index,tab] of ['terminal','monitor','device','mesh'].entries()) {
  const button=$(tab+'-nav');
  button.onclick=()=>showTab(tab);
  button.onkeydown=e=>{
    const tabs=['terminal','monitor','device','mesh'];
    let next;
    if(e.key==='ArrowRight')next=(index+1)%4;
    if(e.key==='ArrowLeft')next=(index+3)%4;
    if(e.key==='Home')next=0;
    if(e.key==='End')next=3;
    if(next!==undefined){e.preventDefault();showTab(tabs[next]);$(tabs[next]+'-nav').focus();}
  };
}

function renderCompanionReference() {
  const query=$('companion-command-search').value.trim().toLocaleLowerCase('de');
  const entries=companionCliCommands.filter(([commands,description])=>
    `${commands.join(' ')} ${description}`.toLocaleLowerCase('de').includes(query));
  $('companion-command-list').replaceChildren(...entries.map(([commands,description])=>{
    const row=node('tr'), syntax=node('td');
    for(const command of commands) {const line=node('div');line.append(node('code','',command));syntax.append(line);}
    row.append(syntax,node('td','',description));return row;
  }));
  $('companion-command-empty').hidden=entries.length>0;
}
$('companion-command-search').oninput=renderCompanionReference;
const companionTabs=['companion-console','companion-reference'];
function showCompanionTab(tab) {
  for(const name of companionTabs) {
    const selected=name===tab, button=$(name+'-nav');
    $(name).hidden=!selected;
    button.setAttribute('aria-selected',String(selected));
    button.tabIndex=selected?0:-1;
  }
  if(tab==='companion-reference')renderCompanionReference();
}
for(const [index,tab] of companionTabs.entries()) {
  const button=$(tab+'-nav');
  button.onclick=()=>showCompanionTab(tab);
  button.onkeydown=e=>{
    let next;
    if(e.key==='ArrowRight'||e.key==='ArrowLeft')next=1-index;
    if(e.key==='Home')next=0;
    if(e.key==='End')next=1;
    if(next!==undefined){e.preventDefault();showCompanionTab(companionTabs[next]);$(companionTabs[next]+'-nav').focus();}
  };
}

const deviceTabs=['device-cli','channel-manager','contact-manager','device-companion','companion-settings'];
function showDeviceTab(tab) {
  for(const name of deviceTabs) {
    const selected=name===tab, button=$(name+'-nav');
    $(name).hidden=!selected;
    button.setAttribute('aria-selected',String(selected));
    button.tabIndex=selected?0:-1;
  }
}
for(const [index,tab] of deviceTabs.entries()) {
  const button=$(tab+'-nav');
  button.onclick=()=>showDeviceTab(tab);
  button.onkeydown=e=>{
    let next;
    if(e.key==='ArrowRight')next=(index+1)%deviceTabs.length;
    if(e.key==='ArrowLeft')next=(index+deviceTabs.length-1)%deviceTabs.length;
    if(e.key==='Home')next=0;
    if(e.key==='End')next=deviceTabs.length-1;
    if(next!==undefined){e.preventDefault();showDeviceTab(deviceTabs[next]);$(deviceTabs[next]+'-nav').focus();}
  };
}

const monitorTabs=['monitor-live','monitor-hops'];
function showMonitorTab(tab) {
  for(const name of monitorTabs) {
    const selected=name===tab, button=$(name+'-nav');
    $(name).hidden=!selected;
    button.setAttribute('aria-selected',String(selected));
    button.tabIndex=selected?0:-1;
  }
  renderLastHops();
  renderRouteDiagnostics();
}
for(const [index,tab] of monitorTabs.entries()) {
  const button=$(tab+'-nav');
  button.onclick=()=>showMonitorTab(tab);
  button.onkeydown=e=>{
    let next;
    if(e.key==='ArrowRight'||e.key==='ArrowLeft')next=1-index;
    if(e.key==='Home')next=0;
    if(e.key==='End')next=1;
    if(next!==undefined){e.preventDefault();showMonitorTab(monitorTabs[next]);$(monitorTabs[next]+'-nav').focus();}
  };
}

// Editing never transmits. Only the form submit makes one TRACE request.

function tracePath() {
  const size=Number($('trace-size').value);
  let path=traceDraft.map(value=>{
    value=value.trim().toLowerCase();
    return value.length===64&&state.contacts[value]?.type===2?value.slice(0,size*2):value;
  });
  if($('trace-return').checked)path=path.concat(path.slice(0,-1).reverse());
  return path;
}
function renderHopEditor(list, draft, validate, redraw) {
  list.replaceChildren();
  draft.forEach((value,index)=>{
    const row=node('li'), input=node('input');
    input.value=value;input.setAttribute('list','trace-contacts');input.setAttribute('aria-label',`Hop ${index+1}: Repeater-ID oder Kontakt`);
    input.placeholder='Repeater-ID oder Kontakt';input.autocomplete='off';input.maxLength=64;
    input.oninput=()=>{draft[index]=input.value;validate();};
    row.append(input);
    for(const [label,delta] of [['↑',-1],['↓',1],['Entfernen',0]]) {
      const button=node('button','button compact',label);button.type='button';
      button.setAttribute('aria-label',delta?`Hop ${index+1} nach ${delta<0?'oben':'unten'}`:`Hop ${index+1} entfernen`);
      button.disabled=delta!==0&&(index+delta<0||index+delta>=draft.length);
      button.onclick=()=>{
        if(delta)[draft[index],draft[index+delta]]=[draft[index+delta],draft[index]];
        else draft.splice(index,1);
        redraw();
      };
      row.append(button);
    }
    list.append(row);
  });
  validate();
}
function renderTraceEditor() {
  renderHopEditor($('trace-hops'), traceDraft, renderTraceValidation, renderTraceEditor);
}
function renderTraceValidation() {
  const size=Number($('trace-size').value), path=tracePath();
  const max=state.trace_limits?.[size]||({1:63,2:53,4:31,8:17})[size];
  const valid=path.length>0&&path.length<=max&&path.every(id=>new RegExp(`^[0-9a-f]{${size*2}}$`).test(id));
  $('trace-validation').textContent=valid?`${path.length} / ${max} Hops`:`1–${max} Hops; jede ID benötigt ${size*2} Hexzeichen.`;
  $('trace-preview').textContent=['Companion',...path.map(id=>id||'?'),'Companion'].join(' → ');
  $('trace-send').disabled=traceBusy||!backendOnline||state.status!=='connected'||!valid;
  $('trace-add').disabled=traceDraft.length>=63;
}
function renderTrace() {
  const options=$('trace-contacts');
  const entries=Object.entries(state.contacts||{}).filter(([,contact])=>contact.type===2&&!contact.unknown)
    .map(([key,contact])=>[key,contact.adv_name||key]);
  const choices=JSON.stringify(entries);
  if(options.dataset.choices!==choices) {
    options.replaceChildren(...entries.map(([key,label])=>{
      const option=node('option');option.value=key;option.label=label;return option;
    }));
    options.dataset.choices=choices;
  }
  renderTraceValidation();
  const results=$('trace-results');
  const opened=new Set([...results.querySelectorAll('details[open]')].map(el=>el.dataset.id));
  results.replaceChildren();
  for(const measurement of state.traces||[]) {
    const details=node('details');details.dataset.id=measurement.id;details.open=opened.has(measurement.id);
    details.append(node('summary','',`${new Date(measurement.timestamp*1000).toLocaleString('de-DE')} · ${traceStatuses[measurement.status]||measurement.status} · ${measurement.id.slice(0,8)}`));
    details.append(node('p','trace-path',['Companion',...measurement.path,'Companion'].join(' → ')));
    if(measurement.error)details.append(node('p','',measurement.error));
    const table=node('table'), head=node('thead'), header=node('tr'), body=node('tbody');
    for(const title of ['Hop','Empfänger','SNR (dB)'])header.append(node('th','',title));
    head.append(header);table.append(head,body);
    [...measurement.path,'Companion'].forEach((id,index)=>{
      const row=node('tr'), snr=measurement.snrs[index];
      row.append(node('td','',index+1),node('td','',measurement.names[index]?`${measurement.names[index]} (${id})`:id),node('td',snr==null?'trace-missing':'',snr==null?'Fehlt':snr.toLocaleString('de-DE')));
      body.append(row);
    });
    details.append(table);results.append(details);
  }
}
$('trace-add').onclick=()=>{traceDraft.push('');renderTraceEditor();document.querySelector('#trace-hops li:last-child input').focus();};
$('trace-size').onchange=renderTraceValidation;
$('trace-return').onchange=renderTraceValidation;
$('trace-form').onsubmit=async event=>{
  event.preventDefault();if($('trace-send').disabled||traceBusy)return;
  const body={path:[...traceDraft],hash_size:Number($('trace-size').value),return_path:$('trace-return').checked};
  traceBusy=true;renderTraceValidation();$('trace-feedback').textContent='';
  try {applyState(await api('/api/trace',body));$('trace-feedback').textContent='TRACE einmal gesendet.';}
  catch(exc){$('trace-feedback').textContent=exc.message;}
  finally{traceBusy=false;renderTraceValidation();}
};
renderTraceEditor();

const meshTabs=['mesh-discovery','manual-trace'];
function showMeshTab(tab) {
  for(const name of meshTabs) {
    const selected=name===tab, button=$(name+'-nav');
    $(name).hidden=!selected;
    button.setAttribute('aria-selected',String(selected));
    button.tabIndex=selected?0:-1;
  }
}
for(const [index,tab] of meshTabs.entries()) {
  const button=$(tab+'-nav');
  button.onclick=()=>showMeshTab(tab);
  button.onkeydown=event=>{
    let next;
    if(event.key==='ArrowRight'||event.key==='ArrowLeft')next=1-index;
    if(event.key==='Home')next=0;
    if(event.key==='End')next=1;
    if(next!==undefined){event.preventDefault();showMeshTab(meshTabs[next]);$(meshTabs[next]+'-nav').focus();}
  };
}

// DIRECT shares the TRACE hop editor, but has different encoding and limits.
let routeTarget=null, routeDraft=[], routeBusy=false;
function routeDiagnostic(target) {
  const route=state.routes?.[target], status=state.route_status?.[target];
  if(!route){
    const contact=state.contacts[target], length=contact?.out_path_len;
    const actual=status?.state==='stale'?'Companion-Pfad muss neu gelesen werden':length===-1||length===255?'FLOOD · kein gespeicherter Pfad':Number.isInteger(length)&&length>=0?`DIRECT · ${length} Hops im Companion · ${chatRouteSummary(target).split(' · ').slice(2).join(' · ')}`:'Companion-Pfad unbekannt';
    return `AUTO · ${actual}`;
  }
  const detail={confirmed:'Vor Versand zurückgelesen',activating:'Routenaktivierung läuft',stale:'Pfadänderung empfangen · erneute Aktivierung beim Versand',failed:status?.error}[status?.state]||'Noch nicht aktiviert';
  return `MANUAL · Konfiguriert: ${route.path.join(' → ')} · ${detail}${status?.path?' · '+status.path.join(' → '):''}${status?.tx==='direct'?' · DIRECT-Versand bestätigt (Hopfolge nicht übermittelt)':''}${state.contacts[target]?.type===3?' · Autonome Room-Synchronisation und Antwortwege sind nicht statisch erzwingbar.':''}`;
}
function chatRouteSummary(target) {
  const route=state.routes?.[target], status=state.route_status?.[target];
  if(route) {
    const detail={confirmed:'aktiviert',activating:'Aktivierung läuft',stale:'veraltet',failed:'Aktivierung fehlgeschlagen'}[status?.state]||'noch nicht aktiviert';
    return `MANUAL · ${route.path.join(' → ')} · ${detail}`;
  }
  if(status?.state==='stale')return 'AUTO · Pfad veraltet';
  const contact=state.contacts[target], length=contact?.out_path_len;
  if(length===-1||length===255)return 'AUTO · FLOOD';
  if(length===0)return 'AUTO · DIRECT · direkt';
  if(Number.isInteger(length)&&length>0&&length<=63) {
    const path=contact.out_path, size=contact.out_path_hash_mode+1;
    const hops=typeof path==='string'&&/^[0-9a-f]+$/i.test(path)&&[1,2,3].includes(size)&&path.length===length*size*2
      ?path.match(new RegExp(`.{${size*2}}`,'g')).join(' → '):`${length} Hops`;
    return `AUTO · DIRECT · ${hops}`;
  }
  return 'AUTO · Pfad unbekannt';
}
function renderRouteDiagnostics() {
  const edit=$('chat-route-edit');
  edit.hidden=!['dm','room'].includes(selection?.kind)||selection.unknown||!state.contacts[selection.target]||selection.target.length!==64;
  edit.textContent=`Routing · ${state.routes?.[selection?.target]?'MANUAL':'AUTO'}`;
  edit.title=selection?routeDiagnostic(selection.target):'';
  const summary=$('chat-route-summary');
  summary.hidden=edit.hidden;
  summary.textContent=edit.hidden?'':chatRouteSummary(selection.target);
  summary.title=edit.title;
  $('repeater-routing-text').textContent=routeDiagnostic($('repeater-target').value);
}
$('chat-route-edit').onclick=()=>{if(['dm','room'].includes(selection?.kind)&&!$('chat-route-edit').hidden)openRouteEditor(selection.target);};
function openRouteEditor(target) {
  routeTarget=target;
  const route=state.routes?.[target];
  routeDraft=route?[...route.path]:[''];
  $('route-title').textContent=`Route · ${contactName(target)}`;
  $('route-mode').value=route?'MANUAL':'AUTO';
  $('route-size').value=route?.hash_size||1;
  $('route-feedback').textContent='';
  $('route-current').textContent=routeDiagnostic(target);
  renderRouteEditor();$('route-dialog').showModal();
}
function routePath() {
  const size=Number($('route-size').value);
  return routeDraft.map(value=>{
    value=value.trim().toLowerCase();
    return value.length===64&&state.contacts[value]?.type===2?value.slice(0,size*2):value;
  });
}
function renderRouteEditor() {
  renderHopEditor($('route-hops'),routeDraft,validateRoute,renderRouteEditor);
}
function validateRoute() {
  const manual=$('route-mode').value==='MANUAL', size=Number($('route-size').value), path=routePath(), max=Math.min(63,Math.floor(64/size));
  const valid=path.length>0&&path.length<=max&&path.every(hop=>hop.length===size*2&&/^[0-9a-f]+$/.test(hop));
  $('route-fields').hidden=!manual;
  const ambiguous=[...new Set(path)].filter(hop=>hop&&Object.entries(state.contacts).filter(([key,c])=>c.type===2&&key.startsWith(hop)).length>1);
  $('route-validation').textContent=manual?`${path.length} / ${max} Hops · ${size*2} Hexzeichen je Hop${ambiguous.length?' · Warnung: mehrdeutige Hashes '+ambiguous.join(', '):''}`:'';
  $('route-preview').textContent=manual?path.join(' → '):'Manuellen Companion-Pfad zurücksetzen; danach automatische Routenerkennung verwenden.';
  $('route-save').disabled=routeBusy||(manual&&!valid);
  $('route-add').disabled=routeBusy||routeDraft.length>=max;
}
$('route-mode').onchange=validateRoute;
$('route-size').onchange=validateRoute;
$('route-add').onclick=()=>{routeDraft.push('');renderRouteEditor();};
$('route-close').onclick=()=>$('route-dialog').close();
$('route-form').onsubmit=async event=>{
  event.preventDefault();if(routeBusy||$('route-save').disabled)return;
  const body={target:routeTarget,mode:$('route-mode').value,hash_size:Number($('route-size').value),path:[...routeDraft]};
  routeBusy=true;validateRoute();
  try {
    applyState(await api('/api/routes',body));
    $('route-current').textContent=routeDiagnostic(routeTarget);
    $('route-feedback').textContent=body.mode==='AUTO'?'AUTO aktiv.':'In SQLite gespeichert. Aktivierung und Rücklesen erfolgen vor dem nächsten Versand.';
  } catch(exc){$('route-feedback').textContent=exc.message;}
  finally{routeBusy=false;validateRoute();}
};
