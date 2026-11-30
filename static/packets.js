// The SDK decodes RX_LOG_DATA on the server. RAW_DATA is opaque application data.
const packetTypes = ['Anfrage', 'Antwort', 'Direktnachricht', 'Bestätigung', 'Knoten-Ankündigung', 'Channel-Nachricht', 'Channel-Daten', 'Anonyme Anfrage', 'Pfad-Antwort', 'Routenverfolgung', 'Mehrteiliges Paket', 'Steuerpaket'];
const packetRoutes = ['Flood mit Transportcode', 'Flood · Verteilung im Mesh', 'Direct · vorgegebene Route', 'Direct mit Transportcode'];

function hopName(hash) {
  const matches=Object.entries(state.contacts).filter(([key])=>key.toLowerCase().startsWith(hash.toLowerCase()));
  return matches.length===1 && matches[0][1].adv_name ? `${matches[0][1].adv_name} (${hash})` : hash;
}

function packetLastHop(event) {
  const p=event.payload||{};
  // Direct routes describe the remaining route, not the received forwarding path.
  // Trace packets use a different path encoding.
  if(event.type!=='RX_LOG_DATA'||![0,1].includes(p.route_type)||p.payload_type===9)return '—';
  if(!Number.isInteger(p.path_len)||p.path_len<0||p.path_len>63)return '—';
  if(p.path_len===0)return 'Direkt';
  const size=p.path_hash_size;
  if(![1,2,3].includes(size)||typeof p.path!=='string'||p.path.length!==p.path_len*size*2||!/^[0-9a-f]+$/i.test(p.path))return '—';
  return p.path.slice(-size*2).toLowerCase();
}

function receivedScopeLabel(scope) {
  if(scope?.status==='unscoped')return 'Ohne Scope';
  if(scope?.status==='scoped'){
    const names=scope.candidates||[];
    if(names.length===1)return `${names[0]} (Code stimmt überein)`;
    if(names.length>1)return `Mehrdeutig: ${names.join(', ')}`;
    return 'Scope vorhanden · Name unbekannt';
  }
  return 'Nicht bestimmbar';
}

function loginDescription(p) {
  const results={sending:'Wird gesendet',sent:'Gesendet',attempt_timeout:'Antwort-Timeout',flood_fallback:'Einmaliger Flood-Fallback',success:'Erfolgreich',rejected:'Abgelehnt',timeout:'Ohne Antwort beendet',error:'Companion-Fehler',cancelled:'Abgebrochen'};
  const name=state.contacts[p.target]?.adv_name||p.target?.slice(0,12)||'Gerät';
  return `${name} · Versuch ${p.attempt}/3 · ${p.mode} / ${(p.route||'unknown').toUpperCase()} · ${results[p.result]||p.result}`;
}

function describePacket(event) {
  const p=event.payload||{}, fields=[];
  const add=(label,value)=>{if(value!==undefined&&value!==null&&value!=='')fields.push([label,String(value)]);};
  const radio=event.type==='RX_LOG_DATA';
  const type=radio ? packetTypes[p.payload_type]||'Unbekanntes Funkpaket' : eventNames[event.type]||event.type;
  if(event.type==='AUTH_LOGIN'){
    add('Ziel',p.target);add('Versuch',`${p.attempt}/3`);add('Routing',`${p.mode} / ${p.route}`);add('Wartezeit',p.timeout==null?null:`${p.timeout} s`);
    return {type,summary:loginDescription(p),fields,message:null};
  }
  const message=typeof p.message==='string'?p.message:typeof p.text==='string'?p.text:null;
  add('Empfangen',new Date(event.time*1000).toLocaleString('de-DE'));
  add('Pakettyp',type);
  if(radio)add('Routing',packetRoutes[p.route_type]||'Nicht verfügbar');
  const channelMessage=(radio&&p.payload_type===5)||event.type==='CHANNEL_MSG_RECV';
  let scopeLabel=null;
  if(channelMessage){
    const scope=[1,2].includes(p.route_type)?{status:'unscoped'}:p.received_scope;
    scopeLabel=radio?receivedScopeLabel(scope):'Nicht übermittelt · nur im Funkpaket verfügbar';
    add('Scope des Absenders',scopeLabel);
    add('Scope-Transportcode',p.received_scope?.code);
    if(p.received_scope?.candidates?.length)add('Scope-Zuordnung','Abgleich mit bekannten Scope-Namen; der 16-Bit-Code kann mehrdeutig sein.');
  }
  const name=p.adv_name||p.chan_name;
  add(p.adv_name?'Knotenname':'Channel',name);
  add('Channel-Kennung',p.chan_hash);
  const key=p.adv_key||p.public_key||p.pubkey_prefix;
  if(typeof key==='string'&&key)add('Knoten',hopName(key));
  if(p.channel_idx!==undefined)add('Channel',state.channels.find(c=>c.index===p.channel_idx)?.name||`Slot ${p.channel_idx}`);
  if(p.adv_type!==undefined)add('Gerätetyp',['Unbekannt','Companion / Chat','Repeater','Room-Server','Sensor'][p.adv_type]||`Typ ${p.adv_type}`);
  if(Number.isFinite(p.adv_lat)&&Number.isFinite(p.adv_lon))add('Position',`${p.adv_lat}, ${p.adv_lon}`);
  if(radio&&Number.isInteger(p.path_len)&&p.path_len>=0&&p.path_len<=63){
    const flood=p.route_type===0||p.route_type===1;
    add(flood?'Bisherige Hops':'Pfadeinträge',p.path_len);
    if(p.path_len===0)add('Pfad',flood?'Direkt empfangen · kein Repeater im Pfad':'Keine Pfadeinträge übermittelt');
    else if(p.payload_type===9)add('Pfad','Trace-Pfad · siehe technische Rohdaten');
    else if([1,2,3].includes(p.path_hash_size)&&typeof p.path==='string'&&p.path.length===p.path_len*p.path_hash_size*2&&/^[0-9a-f]+$/i.test(p.path)){
      const hops=p.path.match(new RegExp(`.{${p.path_hash_size*2}}`,'g')).map(hopName);
      add(flood?'Empfangspfad':'Routing-Pfad',hops.join(' → '));
    }else add('Pfad','Knotenfolge nicht verfügbar');
  }
  const rssi=p.rssi??p.RSSI, snr=p.snr??p.SNR;
  if(rssi!==undefined)add('Signalstärke (RSSI)',`${rssi} dBm`);
  if(snr!==undefined)add('Signal / Rauschen (SNR)',`${snr} dB`);
  if(p.payload_length!==undefined)add('Paketgröße',`${p.payload_length} Bytes`);
  if(p.sender_timestamp!==undefined)add('Sendezeit',new Date(p.sender_timestamp*1000).toLocaleString('de-DE'));
  add('Bestätigungscode',p.code);
  let content;
  if(message!==null)content=message;
  else if(radio&&[0,1,2,5,6,7,8].includes(p.payload_type))content='Inhalt verschlüsselt · kein Klartext verfügbar';
  else if(radio&&p.payload_type===4)content=p.adv_name?`${p.adv_name} meldet sich im Mesh`:'Knoten meldet sich im Mesh';
  else if(radio&&p.payload_type===3)content='Empfangsbestätigung für eine Nachricht';
  else if(event.type==='RAW_DATA')content='Binäre Anwendungsdaten · kein Klartext verfügbar';
  else content=p.address||name||key||'Details und Rohdaten verfügbar';
  const parts=[name,radio?packetRoutes[p.route_type]:null,scopeLabel?`Scope: ${scopeLabel}`:null,content].filter(Boolean);
  return {type,summary:parts.join(' · '),fields,message};
}

function packetDetails(events) {
  const event=events[0],description=describePacket(event),body=node('div','packet-body');
  if(description.message===null)body.append(node('p','packet-summary',description.summary));
  else body.append(node('pre','packet-message',description.message));
  const fields=node('dl','packet-fields');
  for(const [label,value] of description.fields) {
    const row=node('div');row.append(node('dt','',label),node('dd','',value));fields.append(row);
  }
  body.append(fields);
  if(events.length>1) {
    const receptions=node('ul','packet-receptions');
    for(const received of events) {
      const p=received.payload||{};
      const path=describePacket(received).fields.find(([label])=>['Empfangspfad','Routing-Pfad','Pfad'].includes(label))?.[1]||'Pfad nicht verfügbar';
      receptions.append(node('li','',`${new Date(received.time*1000).toLocaleTimeString('de-DE')} · ${path} · RSSI ${p.rssi??p.RSSI??'—'} dBm · SNR ${p.snr??p.SNR??'—'} dB`));
    }
    body.append(receptions);
  }
  const raw=node('details','packet-raw'),summary=node('summary','','Technische Rohdaten');
  raw.append(summary,node('pre','',JSON.stringify(events.length===1?event.payload:events.map(e=>({time:e.time,payload:e.payload})),null,2)));
  body.append(raw);
  return body;
}

// Group exact payload bytes, independent of per-reception route and signal data.
// Missing/malformed raw data must never merge unrelated encrypted packets.
function packetGroupKey(event) {
  const p=event.payload||{};
  if(event.type!=='RX_LOG_DATA'||!Number.isInteger(p.payload_type)||p.payload_type<0||p.payload_type>15
      ||typeof p.pkt_payload!=='string'||!p.pkt_payload.length||p.pkt_payload.length%2||!/^[0-9a-f]+$/i.test(p.pkt_payload))return null;
  const trace=p.payload_type===9?[p.path_len,p.path_hash_size,typeof p.path==='string'?p.path.toLowerCase():p.path]:null;
  return JSON.stringify([p.payload_type,p.payload_ver??0,p.pkt_payload.toLowerCase(),trace]);
}
function groupPackets(events) {
  const groups=[],byKey=new Map();
  for(const event of events.slice().reverse()) {
    const key=packetGroupKey(event);
    let group=key===null?null:byKey.get(key);
    if(!group) {
      group={key,events:[]};groups.push(group);
      if(key!==null)byKey.set(key,group);
    }
    group.events.push(event);
  }
  return groups;
}
