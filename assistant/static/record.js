const $ = id => document.getElementById(id);
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const LABELS = {
  uploading: 'Загрузка',
  queued: 'В очереди на разбор',
  processing: 'Идёт разбор',
  error: 'Ошибка разбора',
  ready: 'Протокол готов',
};
const MIME_TYPES = ['audio/webm;codecs=opus', 'audio/mp4', 'audio/ogg;codecs=opus'];

function recordingAPI(profile, csrf) {
  const base = `/record/api/${profile}`;
  return async (path = '', method = 'GET', data) => {
    const body = data instanceof Blob ? data : data === undefined ? undefined : JSON.stringify(data);
    const headers = { 'X-CSRF-Token': csrf };
    if (body !== undefined) headers['Content-Type'] = data instanceof Blob ? 'application/octet-stream' : 'application/json';
    const response = await fetch(base + path, { method, headers, body, signal: AbortSignal.timeout?.(20000) });
    if (response.status === 401) throw new Error('Сессия закончилась. Войдите на стенд и откройте рекордер.');
    if (!response.ok) {
      const result = await response.json().catch(() => ({}));
      throw new Error(typeof result.detail === 'string' ? result.detail : `Сервер вернул ошибку ${response.status}.`);
    }
    return response.status === 204 ? null : response.json();
  };
}

async function openQueue(profile) {
  const db = await new Promise((resolve, reject) => {
    const open = indexedDB.open(`assistant-recorder:${profile}`, 1);
    open.onupgradeneeded = () => {
      open.result.createObjectStore('sessions', { keyPath: 'id' });
      open.result.createObjectStore('parts');
    };
    open.onsuccess = () => resolve(open.result);
    open.onerror = () => reject(open.error);
  });

  function transaction(stores, mode, run) {
    return new Promise((resolve, reject) => {
      const tx = db.transaction(stores, mode);
      const result = run(tx);
      tx.oncomplete = () => resolve(result?.result);
      tx.onabort = () => reject(tx.error);
    });
  }

  const pending = () => transaction('sessions', 'readonly', tx => tx.objectStore('sessions').getAll());
  const save = session => transaction('sessions', 'readwrite', tx => tx.objectStore('sessions').put(session));
  const part = (id, index) => transaction('parts', 'readonly', tx => tx.objectStore('parts').get([id, index]));
  const append = (session, blob) => transaction(['sessions', 'parts'], 'readwrite', tx => {
    tx.objectStore('parts').add(blob, [session.id, session.count - 1]);
    tx.objectStore('sessions').put(session);
  });
  const forget = id => transaction(['sessions', 'parts'], 'readwrite', tx => {
    tx.objectStore('parts').delete(IDBKeyRange.bound([id, 0], [id, Infinity]));
    tx.objectStore('sessions').delete(id);
  });
  return { pending, save, part, append, forget };
}

async function syncRecording(queue, api, session) {
  const path = `/${session.id}`;
  const remote = await api(path, 'PUT', session.details);
  if (remote.status === 'uploading') {
    for (let index = remote.received; index < session.count; index++) {
      const blob = await queue.part(session.id, index);
      if (!blob) throw new Error('В браузере отсутствует часть записи.');
      await api(`${path}/parts/${index}`, 'PUT', blob);
    }
  }
  if (!session.endedAt) return false;
  await api(`${path}/finish`, 'POST', { count: session.count, ended_at: session.endedAt });
  await queue.forget(session.id);
  return true;
}

function soundMeter(context, stream, mixer) {
  const source = context.createMediaStreamSource(stream);
  const analyser = context.createAnalyser();
  const samples = new Float32Array(analyser.fftSize);
  source.connect(analyser);
  if (mixer) {
    const gain = context.createGain();
    gain.gain.value = 0.5;
    source.connect(gain).connect(mixer);
  }
  return () => {
    analyser.getFloatTimeDomainData(samples);
    let power = 0;
    for (const sample of samples) power += sample * sample;
    return Math.sqrt(power / samples.length);
  };
}

function stopTracks(...streams) {
  for (const stream of streams) {
    stream?.getTracks().forEach(track => track.stop());
  }
}

function timerText(seconds) {
  const units = [Math.floor(seconds / 60), seconds % 60];
  return units.map(value => String(value).padStart(2, '0')).join(':');
}

function recorderPage(app) {
  const { profile, csrf, partBytes, maxBytes } = app.dataset;
  const api = recordingAPI(profile, csrf);
  const preferences = ['capture-mode', 'microphone', 'recognition', 'delivery', 'recipients', 'confirm-record'];
  const key = `assistant-record-preferences:${profile}`;
  const toggle = $('record-toggle');
  const status = $('capture-status');
  const uploadStatus = $('upload-status');
  const error = $('record-error');
  const mode = $('capture-mode');
  const mic = $('microphone');
  const title = $('meeting-title');
  const file = $('audio-file');
  const tabCapture = !!navigator.mediaDevices?.getDisplayMedia &&
    !(navigator.userAgentData?.mobile || /Android|iPhone|iPad|Mobile/i.test(navigator.userAgent));
  const canRecord = !!(navigator.mediaDevices?.getUserMedia && window.AudioContext && window.MediaRecorder);
  let preferredMic = '';
  let queue;
  let control = false;
  let busy = false;
  let active;
  let syncing = false;
  let syncAgain = false;
  let fileBeingStored;

  function showError(message) {
    error.textContent = message;
    error.hidden = !message;
  }

  function controls() {
    toggle.disabled = !control || !canRecord || busy;
    $('mic-test').disabled = !control || !canRecord || busy || !!active;
    $('upload-file').disabled = !control || busy || !!active;
    for (const field of [title, file, ...preferences.map($)]) field.disabled = busy || !!active;
  }

  function updateSettings() {
    $('capture-hint').hidden = mode.value !== 'tab';
    $('recipient-field').hidden = $('delivery').value !== 'email';
  }

  function savePreferences() {
    const state = Object.fromEntries(preferences.map(id => [id, id === 'confirm-record' ? $(id).checked : $(id).value]));
    try { localStorage.setItem(key, JSON.stringify(state)); } catch { /* browser storage is unavailable */ }
  }

  function loadPreferences() {
    let state = {};
    try { state = JSON.parse(localStorage.getItem(key) || '{}'); } catch { /* use defaults */ }
    preferredMic = state.microphone || '';
    for (const id of preferences) {
      const field = $(id);
      if (id === 'confirm-record') field.checked = state[id] !== false;
      else if (id !== 'microphone' && state[id]) {
        const options = field.options && Array.from(field.options);
        if (!options || options.some(option => option.value === state[id] && !option.disabled)) field.value = state[id];
      }
      field.addEventListener('change', () => {
        if (id === 'microphone') preferredMic = mic.value;
        updateSettings();
        savePreferences();
      });
    }
    if (!tabCapture) {
      mode.value = 'mic';
      mode.options[0].disabled = true;
    }
    updateSettings();
  }

  async function listMicrophones() {
    const devices = await navigator.mediaDevices?.enumerateDevices();
    if (!devices) return;
    const inputs = devices.filter(device => device.kind === 'audioinput' && device.deviceId && device.deviceId !== 'default');
    mic.replaceChildren(new Option('Системный микрофон', ''), ...inputs.map((device, index) =>
      new Option(device.label || `Микрофон ${index + 1}`, device.deviceId)));
    mic.value = inputs.some(input => input.deviceId === preferredMic) ? preferredMic : '';
  }

  function microphone() {
    return navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true,
        ...(mic.value ? { deviceId: { exact: mic.value } } : {}) },
    });
  }

  function captureError(cause) {
    if (cause.name === 'NotAllowedError') return 'Разрешите браузеру доступ к микрофону или выберите вкладку.';
    if (cause.name === 'NotFoundError' || cause.name === 'OverconstrainedError') return 'Микрофон недоступен. Выберите другой.';
    return cause.message || 'Не удалось получить звук.';
  }

  function meeting(extension, fileBytes = 0) {
    if (!title.value.trim() || !title.reportValidity()) throw new Error('Укажите название встречи.');
    const recipients = $('delivery').value === 'email' ? $('recipients').value.split(/[,;\s]+/).filter(Boolean) : [];
    if ($('delivery').value === 'email' && (!recipients.length || recipients.some(address => !/^[^@]+@[^@]+\.[^@]+$/.test(address)))) {
      throw new Error('Укажите почтовые адреса участников.');
    }
    return {
      id: crypto.randomUUID(), details: { title: title.value.trim(), extension, provider: $('recognition').value, recipients },
      count: 0, size: 0, createdAt: new Date().toISOString(), endedAt: null, fileBytes,
    };
  }

  async function storeBlob(session, blob) {
    for (let offset = 0; offset < blob.size; offset += Number(partBytes)) {
      const part = blob.slice(offset, offset + Number(partBytes));
      const next = { ...session, count: session.count + 1, size: session.size + part.size };
      if (next.size > Number(maxBytes)) throw new Error('Запись достигла предела в 512 МБ.');
      await queue.append(next, part);
      Object.assign(session, next);
    }
  }

  function drawRecent(items) {
    const date = new Intl.DateTimeFormat('ru', { dateStyle: 'short', timeStyle: 'short' });
    $('empty-recent').hidden = !!items.length;
    $('recent').replaceChildren(...items.map(item => {
      const li = document.createElement('li');
      const link = document.createElement('a');
      link.href = `/record/${profile}/meeting/${item.id}`;
      link.textContent = item.title;
      const meta = document.createElement('small');
      meta.textContent = `${date.format(new Date(item.ended_at || item.created_at))} · ${LABELS[item.status]}`;
      li.append(link, meta);
      return li;
    }));
  }

  async function sync() {
    if (!control || !queue) return;
    if (syncing) {
      syncAgain = true;
      return;
    }
    syncing = true;
    try {
      const sessions = await queue.pending();
      let waiting = 0;
      for (const session of sessions) {
        if (session.id === fileBeingStored || !session.count) continue;
        try {
          if (await syncRecording(queue, api, session) && !active) {
            status.textContent = 'Запись передана. Протокол появится в теме «🎥 Встречи».';
          }
        } catch (cause) {
          waiting++;
          const reason = !navigator.onLine || cause instanceof TypeError || cause.name === 'TimeoutError'
            ? 'Нет связи с сервером.'
            : cause.message;
          uploadStatus.textContent = `${reason} Куски сохранены в этом браузере. Отправка повторится.`;
        }
      }
      uploadStatus.hidden = !waiting;
      await api().then(drawRecent).catch(() => {});
    } catch {
      showError('Не удалось прочитать очередь записей. Откройте рекордер снова.');
    } finally {
      syncing = false;
      if (syncAgain) {
        syncAgain = false;
        void sync();
      }
    }
  }

  async function recover() {
    for (const session of await queue.pending()) {
      if (session.endedAt) continue;
      if (!session.count || (session.fileBytes && session.fileBytes !== session.size)) {
        await queue.forget(session.id);
        if (session.fileBytes) showError('Копирование файла прервалось. Выберите файл и загрузите его снова.');
        continue;
      }
      session.endedAt = session.lastPartAt || session.createdAt;
      await queue.save(session);
    }
  }

  async function testMicrophone() {
    let context, stream, heard = false;
    busy = true;
    controls();
    showError('');
    try {
      context = new AudioContext();
      stream = await microphone();
      await context.resume();
      await listMicrophones();
      const measure = soundMeter(context, stream);
      const until = performance.now() + 5000;
      status.textContent = 'Говорите в микрофон.';
      while (performance.now() < until) {
        const level = measure();
        heard ||= level >= 0.012;
        $('mic-level').value = Math.min(level * 5, 1);
        await sleep(70);
      }
      status.textContent = heard ? 'Слышу вас. Микрофон готов.' : 'Тишина. Проверьте или выберите другой микрофон.';
    } catch (cause) {
      showError(captureError(cause));
    } finally {
      stopTracks(stream);
      if (context) void context.close();
      $('mic-level').value = 0;
      busy = false;
      controls();
    }
  }

  async function start() {
    let context, display, stream, session;
    showError('');
    try {
      const type = MIME_TYPES.find(value => MediaRecorder.isTypeSupported(value));
      const extension = type?.split(/[\/;]/)[1] || 'webm';
      session = meeting(extension);
      if ($('confirm-record').checked && !window.confirm('Участники предупреждены о записи встречи?')) return;
      busy = true;
      controls();
      context = new AudioContext();
      const resumed = context.resume();
      void resumed.catch(() => {});
      if (mode.value === 'tab') {
        display = await navigator.mediaDevices.getDisplayMedia({
          video: { displaySurface: 'browser' }, audio: true, selfBrowserSurface: 'exclude',
          systemAudio: 'exclude', surfaceSwitching: 'exclude',
        });
        if (!display.getAudioTracks().length) {
          throw new Error('Вкладка передаётся без звука. Включите «Поделиться звуком вкладки».');
        }
      }
      stream = await microphone();
      await resumed;
      await listMicrophones();
      const mixer = context.createMediaStreamDestination();
      const micMeter = soundMeter(context, stream, mixer);
      const tabMeter = display ? soundMeter(context, display, mixer) : () => 0;
      const recorder = new MediaRecorder(mixer.stream, { ...(type ? { mimeType: type } : {}), audioBitsPerSecond: 64000 });
      session.details.extension = recorder.mimeType.split(/[\/;]/)[1] || extension;
      await queue.save(session);
      let saved = Promise.resolve();
      let endedAt;
      let lastSound = Date.now();
      const started = lastSound;

      function stop(reason) {
        if (recorder.state === 'inactive') return;
        endedAt = new Date().toISOString();
        busy = true;
        controls();
        status.textContent = reason;
        recorder.stop();
      }

      const levels = setInterval(() => {
        const micLevel = micMeter(), tabLevel = tabMeter();
        $('mic-level').value = Math.min(micLevel * 5, 1);
        $('tab-level').value = Math.min(tabLevel * 5, 1);
        const now = Date.now();
        $('timer').textContent = timerText(Math.floor((now - started) / 1000));
        if (Math.max(micLevel, tabLevel) >= 0.012) lastSound = now;
        $('silence').hidden = now - lastSound < 20000;
        if (now - lastSound >= 20 * 60 * 1000) stop('Запись остановлена после 20 минут тишины.');
        if (now - started >= 4 * 60 * 60 * 1000) stop('Запись достигла предельной длительности.');
      }, 200);

      recorder.ondataavailable = event => {
        if (!event.data.size) return;
        const lastPartAt = new Date().toISOString();
        saved = saved.then(async () => {
          session.lastPartAt = lastPartAt;
          await storeBlob(session, event.data);
          void sync();
        });
        saved.catch(() => {
          showError('Локальное хранилище переполнено. Сохраняем уже записанные части.');
          stop('Запись остановлена.');
        });
      };
      recorder.onerror = () => {
        showError('Браузер прервал запись. Сохраняем доступные части.');
        stop('Запись прервана.');
      };
      recorder.onstop = async () => {
        clearInterval(levels);
        stopTracks(display, stream, mixer.stream);
        void context.close();
        for (const id of ['mic-level', 'tab-level']) $(id).value = 0;
        $('silence').hidden = true;
        toggle.textContent = 'Начать запись';
        delete toggle.dataset.recording;
        try {
          await saved.catch(() => {});
          if (session.count) {
            session.endedAt = endedAt || new Date().toISOString();
            await queue.save(session);
          } else {
            await queue.forget(session.id);
            showError('Браузер не получил аудио. Проверьте микрофон и начните снова.');
          }
          void sync();
        } catch {
          showError('Запись не удалось завершить в браузере. Откройте эту страницу снова.');
        } finally {
          active = null;
          busy = false;
          controls();
        }
      };

      recorder.start(10000);
      active = { stop };
      const tracks = display?.getTracks() || stream.getAudioTracks();
      for (const track of tracks) {
        const closed = () => stop(display ? 'Захват вкладки завершён.' : 'Микрофон отключён.');
        track.addEventListener('ended', closed, { once: true });
        if (track.readyState === 'ended') closed();
      }
      if (!endedAt) {
        busy = false;
        status.textContent = 'Идёт запись.';
      }
      $('timer').textContent = '00:00';
      toggle.textContent = 'Остановить запись';
      toggle.dataset.recording = '';
      controls();
    } catch (cause) {
      stopTracks(display, stream);
      if (context) void context.close();
      if (session) await queue.forget(session.id).catch(() => {});
      showError(captureError(cause));
      busy = false;
      controls();
    }
  }

  async function uploadFile() {
    showError('');
    const selected = file.files[0];
    const extension = selected?.name.split('.').pop().toLowerCase();
    if (!selected || !['mp3', 'm4a', 'mp4', 'wav'].includes(extension)) {
      showError('Выберите MP3, M4A, MP4 или WAV.');
      return;
    }
    if (!selected.size || selected.size > Number(maxBytes)) {
      showError('Размер файла должен быть от 1 байта до 512 МБ.');
      return;
    }
    if (!title.value.trim()) title.value = selected.name.slice(0, -extension.length - 1).slice(0, 160);
    let session;
    try {
      session = meeting(extension, selected.size);
      busy = true;
      fileBeingStored = session.id;
      controls();
      status.textContent = 'Сохраняем файл в браузере.';
      await queue.save(session);
      await storeBlob(session, selected);
      session.endedAt = new Date().toISOString();
      await queue.save(session);
      file.value = '';
      status.textContent = 'Отправляем запись.';
    } catch (cause) {
      if (fileBeingStored) await queue.forget(fileBeingStored).catch(() => {});
      status.textContent = 'Файл не загружен.';
      showError(cause.message || 'Не удалось сохранить файл в браузере.');
    } finally {
      fileBeingStored = null;
      busy = false;
      controls();
      void sync();
    }
  }

  toggle.addEventListener('click', () => active ? active.stop('Запись остановлена. Отправляем последние части.') : void start());
  $('mic-test').addEventListener('click', testMicrophone);
  $('upload-file').addEventListener('click', uploadFile);
  navigator.mediaDevices?.addEventListener('devicechange', () => { void listMicrophones().catch(() => {}); });
  window.addEventListener('online', sync);
  window.addEventListener('focus', sync);
  window.addEventListener('beforeunload', event => {
    if (active || fileBeingStored) event.preventDefault();
  });

  async function initialize() {
    loadPreferences();
    void listMicrophones().catch(() => {});
    if (!navigator.locks || !window.indexedDB) {
      void api().then(drawRecent).catch(() => {});
      showError('Откройте рекордер по HTTPS или на localhost в современном браузере.');
      return;
    }
    await navigator.locks.request(key, { ifAvailable: true }, async lock => {
      if (!lock) {
        showError('Рекордер этого профиля открыт в другой вкладке.');
        void api().then(drawRecent).catch(() => {});
        setInterval(() => { void api().then(drawRecent).catch(() => {}); }, 4000);
        return;
      }
      queue = await openQueue(profile);
      await recover();
      control = true;
      controls();
      if (!canRecord) status.textContent = 'Захват звука недоступен. Можно загрузить готовый файл.';
      void sync();
      setInterval(sync, 4000);
      await new Promise(() => {});
    });
  }

  void initialize().catch(() => showError('Браузер не открыл хранилище записей.'));
}

function recordingDetail(app) {
  const { profile, id, csrf } = app.dataset;
  const api = recordingAPI(profile, csrf);
  if ($('record-processing')) {
    setInterval(async () => {
      try {
        const { status: state } = await api(`/${id}`);
        if (state === 'ready' || state === 'error') location.reload();
      } catch { /* keep the current details visible */ }
    }, 3500);
  }
  for (const button of app.querySelectorAll('[data-action]')) {
    button.addEventListener('click', async () => {
      const action = button.dataset.action;
      if (action === 'delete' && !window.confirm('Удалить файлы встречи и индекс расшифровки?')) return;
      if (action === 'approve' && !window.confirm('Утвердить протокол и разослать поручения?')) return;
      button.disabled = true;
      try {
        if (action === 'delete') {
          await api(`/${id}`, 'DELETE');
          location.assign(`/record?profile=${profile}`);
        } else {
          const data = action === 'approve' ? { revision: Number(button.dataset.revision) } : undefined;
          await api(`/${id}/${action}`, 'POST', data);
          location.reload();
        }
      } catch (cause) {
        $('detail-status').textContent = cause.message;
        button.disabled = false;
      }
    });
  }
}

if ($('record-app')) recorderPage($('record-app'));
if ($('record-detail')) recordingDetail($('record-detail'));
