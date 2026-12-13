// Transcrição ao vivo pelo Gemini Live (WebSocket, áudio PCM 16 kHz).

// ============================================================
// TRANSCRIÇÃO AO VIVO (Gemini Live)
// ============================================================
// Cada fonte (cliente e técnico) abre uma sessão WebSocket com o Gemini Live.
// O áudio vai em blocos de 100 ms (PCM 16 kHz) e o texto volta enquanto a
// pessoa fala: rascunhos (interim) e a frase final a cada pausa. A chave fica
// no servidor; o navegador usa um token temporário de uso único.
// Se o ao vivo falhar, os trechos de 10 s ficam pendentes e a transcrição em
// lote (transcribePending) cobre a lacuna.
const PCM_WORKLET = `class PcmTap extends AudioWorkletProcessor{constructor(){super();this.buf=new Int16Array(1600);this.n=0}process(inputs){const ch=inputs[0]&&inputs[0][0];if(ch){for(let i=0;i<ch.length;i++){const s=Math.max(-1,Math.min(1,ch[i]));this.buf[this.n++]=s<0?s*32768:s*32767;if(this.n===1600){this.port.postMessage(this.buf.buffer,[this.buf.buffer]);this.buf=new Int16Array(1600);this.n=0}}}return true}}registerProcessor('pcm-tap',PcmTap);`;
const LIVE_SESSION_MS = 9 * 60 * 1000; // a sessão do Gemini dura no máximo 10 min
const LIVE_MAX_QUEUE = 600;             // até 60 s de áudio guardados durante reconexões
let liveAudioCtxPromise = null;

function getLiveAudioContext() {
  if (!liveAudioCtxPromise) {
    liveAudioCtxPromise = (async () => {
      const ctx = new AudioContext({ sampleRate: 16000 });
      const url = URL.createObjectURL(new Blob([PCM_WORKLET], { type: 'application/javascript' }));
      try { await ctx.audioWorklet.addModule(url); } finally { URL.revokeObjectURL(url); }
      return ctx;
    })().catch((error) => { liveAudioCtxPromise = null; throw error; });
  }
  return liveAudioCtxPromise.then(async (ctx) => { if (ctx.state === 'suspended') await ctx.resume(); return ctx; });
}

function bufferToBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  let binary = '';
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return btoa(binary);
}

function createLiveTranscriber(stream, source) {
  const attendanceId = state.attendanceId;
  const createdAt = Date.now();
  const baseOffset = (createdAt - state.startedAt) / 1000;
  const queue = [];
  let ws = null;
  let ready = false;
  let stopped = false;
  let gaveUp = false;
  let everReady = false; // só cobre trechos depois que a sessão abriu de fato
  let failures = 0;
  let coveredSince = createdAt; // null: o ao vivo não cobre o áudio atual
  let framesSeen = 0;           // blocos de 100 ms desde o início (relógio do áudio)
  let sessionStartFrame = 0;
  let activityStart = null;
  let rotateTimer = null;
  let finalWaiter = null;
  let audioNodes = [];
  let unsaved = [];
  let saveTimer = null;

  const now = () => (Date.now() - state.startedAt) / 1000;
  const round2 = (value) => Math.round(value * 100) / 100;

  const saveNow = async () => {
    clearTimeout(saveTimer); saveTimer = null;
    if (!unsaved.length) return;
    const batch = unsaved.splice(0, 50);
    try { await api(`/api/attendances/${attendanceId}/live-segments`, { method: 'POST', body: { segments: batch } }); }
    catch (_) { unsaved.unshift(...batch); }
    if (unsaved.length && !saveTimer) saveTimer = setTimeout(saveNow, 3000);
  };
  const scheduleSave = () => { if (!saveTimer) saveTimer = setTimeout(saveNow, 1500); };

  const giveUp = (reason) => {
    if (gaveUp) return;
    gaveUp = true; coveredSince = null; ready = false;
    try { ws?.close(); } catch (_) { /* já fechado */ }
    state.interim[source] = ''; renderTranscript();
    toast(`Transcrição ao vivo do ${source} indisponível${reason ? ` (${reason})` : ''}. O áudio continua salvo e será transcrito em lote.`, 'error');
  };

  const flush = () => {
    while (ready && ws && ws.readyState === WebSocket.OPEN && queue.length) {
      ws.send(JSON.stringify({ realtimeInput: { audio: { data: bufferToBase64(queue.shift()), mimeType: 'audio/pcm;rate=16000' } } }));
    }
  };

  const onFrame = (buffer) => {
    if (stopped || gaveUp) return;
    framesSeen++;
    queue.push(buffer);
    if (queue.length > LIVE_MAX_QUEUE) { queue.shift(); coveredSince = null; } // áudio perdido: o lote cobre
    flush();
  };

  const handleMessage = async (socket, event) => {
    let msg;
    try { msg = JSON.parse(typeof event.data === 'string' ? event.data : await event.data.text()); } catch (_) { return; }
    if (socket !== ws && !finalWaiter) return;
    if (msg.setupComplete) {
      ready = true; everReady = true; failures = 0;
      sessionStartFrame = framesSeen - queue.length; // primeiro bloco desta sessão
      if (coveredSince === null && !gaveUp) coveredSince = Date.now();
      flush();
      return;
    }
    if (msg.voiceActivity?.type === 'ACTIVITY_START') {
      const offset = parseFloat(msg.voiceActivity.audioOffset) || 0;
      activityStart = baseOffset + sessionStartFrame * 0.1 + offset;
    }
    const content = msg.serverContent;
    if (!content) return;
    if (content.interimInputTranscription?.text) {
      state.interim[source] = content.interimInputTranscription.text;
      if (attendanceId === state.attendanceId) renderTranscript();
    }
    const text = content.inputTranscription?.text?.trim();
    if (text) {
      const end = now();
      const segment = { source, start: round2(Math.max(0, activityStart ?? end - 3)), end: round2(end), text: text.slice(0, 5000) };
      activityStart = null;
      state.interim[source] = '';
      if (attendanceId === state.attendanceId) {
        state.transcripts.push(segment);
        state.transcripts.sort((a, b) => a.start - b.start);
        renderTranscript();
        $('transcriptionStatus').textContent = `${state.transcripts.length} fala(s) · transcrição ao vivo`;
      }
      unsaved.push(segment); scheduleSave();
      if (finalWaiter) finalWaiter();
    }
  };

  // Encerra uma sessão sem perder a última frase: avisa o fim do áudio e
  // espera a frase final (até 3 s) antes de fechar.
  const endSession = (socket) => new Promise((resolve) => {
    if (!socket || socket.readyState !== WebSocket.OPEN) { resolve(); return; }
    const done = () => { finalWaiter = null; clearTimeout(timer); try { socket.close(); } catch (_) { /* ok */ } resolve(); };
    const timer = setTimeout(done, 3000);
    finalWaiter = state.interim[source] ? done : null;
    if (!finalWaiter) setTimeout(done, 600);
    try { socket.send(JSON.stringify({ realtimeInput: { audioStreamEnd: true } })); } catch (_) { done(); }
  });

  const retry = (reason) => {
    if (stopped || gaveUp) return;
    failures++;
    if (failures > 3) { giveUp(reason); return; }
    setTimeout(connect, 1000 * failures);
  };

  const connect = async () => {
    if (stopped || gaveUp) return;
    ready = false;
    let info;
    try { info = await api(`/api/attendances/${attendanceId}/live-token`, { method: 'POST' }); }
    catch (error) { retry(error.message); return; }
    if (stopped || gaveUp) return;
    const socket = new WebSocket(`${info.ws_url}?access_token=${encodeURIComponent(info.token)}`);
    ws = socket;
    socket.onopen = () => socket.send(JSON.stringify({ setup: info.setup }));
    socket.onmessage = (event) => handleMessage(socket, event);
    socket.onclose = (event) => {
      if (socket !== ws) return; // sessão antiga, trocada de propósito
      ready = false;
      if (!stopped) retry(event.reason || `conexão encerrada (${event.code})`);
    };
    clearTimeout(rotateTimer);
    rotateTimer = setTimeout(rotate, LIVE_SESSION_MS);
  };

  const rotate = async () => {
    if (stopped || gaveUp) return;
    const old = ws;
    ready = false;  // os blocos novos esperam na fila
    ws = null;
    await endSession(old);
    connect();
  };

  (async () => {
    try {
      const ctx = await getLiveAudioContext();
      const input = ctx.createMediaStreamSource(stream);
      const tap = new AudioWorkletNode(ctx, 'pcm-tap');
      const mute = ctx.createGain();
      mute.gain.value = 0;
      tap.port.onmessage = (event) => onFrame(event.data);
      input.connect(tap); tap.connect(mute); mute.connect(ctx.destination);
      audioNodes = [input, tap, mute];
    } catch (error) { giveUp(error.message); return; }
    connect();
  })();

  return {
    // O trecho de 10 s que começou em chunkStartMs já está coberto pelo ao vivo?
    covers: (chunkStartMs) => everReady && coveredSince !== null && coveredSince <= chunkStartMs,
    stop: async () => {
      stopped = true;
      clearTimeout(rotateTimer);
      audioNodes.forEach((node) => { try { node.disconnect(); } catch (_) { /* ok */ } });
      if (ready && ws) { flush(); await endSession(ws); } else { try { ws?.close(); } catch (_) { /* ok */ } }
      state.interim[source] = '';
      if (attendanceId === state.attendanceId) renderTranscript();
      await saveNow();
    },
  };
}
