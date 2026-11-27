(config) => {
    if (location.origin !== config.origin) return;

    const canvas = document.createElement("canvas");
    canvas.width = 1280;
    canvas.height = 720;
    const paint = canvas.getContext("2d", { alpha: false });
    const peers = new Set();
    const microphoneTracks = new Set();
    const cameraTracks = new Set();
    const remote = new Map();
    let audio, microphone, analyser, captureBus, video;
    let capturing = false;
    let lastVoice = -Infinity;
    let pendingChunks = 0;
    let bridge = Promise.resolve();
    let bridgeError = "";
    let playing = false;
    let mouthLevel = 0;
    let nextBlink = 2700;
    let fileInput;

    const unpack = (data) => Uint8Array.from(atob(data), c => c.charCodeAt(0));
    const frames = Promise.all(config.frames.map(data =>
        createImageBitmap(new Blob([unpack(data)], { type: "image/jpeg" }))
    ));

    function startAudio() {
        if (audio) return;
        audio = new AudioContext({ sampleRate: 16000 });
        microphone = audio.createMediaStreamDestination();
        analyser = audio.createAnalyser();
        analyser.fftSize = 512;
        analyser.connect(microphone);

        captureBus = audio.createGain();
        captureBus.channelCount = 1;
        captureBus.channelCountMode = "explicit";
        const silence = audio.createConstantSource();
        silence.offset.value = 0;
        silence.connect(captureBus);
        silence.start();
        // An in-page processor works with the meeting's CSP and requires no worklet URL.
        const processor = audio.createScriptProcessor(2048, 1, 1);
        const silent = audio.createGain();
        silent.gain.value = 0;
        captureBus.connect(processor).connect(silent).connect(audio.destination);
        processor.onaudioprocess = ({ inputBuffer }) => {
            if (!capturing || bridgeError) return;
            const samples = inputBuffer.getChannelData(0);
            const pcm = new DataView(new ArrayBuffer(samples.length * 2));
            let power = 0;
            for (let i = 0; i < samples.length; i++) {
                const value = Math.max(-1, Math.min(1, samples[i]));
                power += value * value;
                pcm.setInt16(i * 2, Math.round(value * 32767), true);
            }
            if (Math.sqrt(power / samples.length) > 0.012) lastVoice = performance.now();
            if (pendingChunks >= 32) {
                bridgeError = "Обработка звука отстаёт от встречи";
                return;
            }
            const packet = btoa(String.fromCharCode(...new Uint8Array(pcm.buffer)));
            pendingChunks++;
            bridge = bridge.then(() => window.meetingPCM(packet))
                .catch(() => { bridgeError = "Не удалось передать звук из Chromium"; })
                .finally(() => { pendingChunks--; });
        };
    }

    function draw(portraits, waveform) {
        // Плавный рот: уровень сглаживается (быстрее открывается, медленнее закрывается),
        // соседние кадры закрыт → приоткрыт → открыт смешиваются по прозрачности.
        let target = 0;
        if (analyser && playing) {
            analyser.getFloatTimeDomainData(waveform);
            target = Math.sqrt(waveform.reduce((sum, value) => sum + value * value, 0) / waveform.length);
        }
        mouthLevel += (target - mouthLevel) * (target > mouthLevel ? 0.3 : 0.12);
        const t = Math.min(1.6, Math.max(0, (mouthLevel - 0.012) / 0.085));
        const steps = [0, 1, 3];
        const base = Math.floor(t);
        const mix = t - base;
        const now = performance.now();
        const blink = t < 0.15 && now >= nextBlink && now < nextBlink + 145;
        if (now >= nextBlink + 145) nextBlink = now + 2900 + 1600 * Math.random();
        paint.fillStyle = "#202936";
        paint.fillRect(0, 0, canvas.width, canvas.height);
        paint.globalAlpha = 1;
        paint.drawImage(portraits[blink ? 4 : steps[base]], 280, 0, 720, 720);
        if (!blink && mix > 0.02 && base + 1 < steps.length) {
            paint.globalAlpha = mix;
            paint.drawImage(portraits[steps[base + 1]], 280, 0, 720, 720);
            paint.globalAlpha = 1;
        }
        paint.fillStyle = "#132033";
        paint.fillRect(36, 620, 340, 68);
        paint.fillStyle = "#fff";
        paint.font = "bold 32px system-ui, sans-serif";
        paint.fillText("ИИ-агент", 60, 664);
    }

    async function startVideo() {
        const portraits = await frames;
        if (!video) {
            const waveform = new Float32Array(512);
            const fps = 24;
            draw(portraits, waveform);
            video = canvas.captureStream(fps);
            setInterval(() => draw(portraits, waveform), 1000 / fps);
        }
        return video;
    }

    const devices = navigator.mediaDevices;
    const originalGetUserMedia = devices.getUserMedia.bind(devices);
    devices.getUserMedia = async (constraints) => {
        if (!constraints?.audio && !constraints?.video) return originalGetUserMedia(constraints);
        const tracks = [];
        if (constraints.video) {
            const track = config.static
                ? (await originalGetUserMedia({video: constraints.video})).getVideoTracks()[0]
                : (await startVideo()).getVideoTracks()[0].clone();
            tracks.push(track);
            cameraTracks.add(track.id);
        }
        if (constraints.audio) {
            startAudio();
            await audio.resume();
            const track = microphone.stream.getAudioTracks()[0].clone();
            tracks.push(track);
            microphoneTracks.add(track.id);
        }
        return new MediaStream(tracks);
    };

    function attachRemote(track, peer) {
        if (track.kind !== "audio" || remote.has(track) || track.readyState === "ended") return;
        startAudio();
        const stream = new MediaStream([track]);
        // Chromium needs a playing media element to deliver a remote audio track to Web Audio.
        const playback = new Audio();
        playback.srcObject = stream;
        playback.play().catch(() => {});
        const input = audio.createMediaStreamSource(stream);
        input.connect(captureBus);
        const detach = () => {
            input.disconnect();
            playback.pause();
            playback.srcObject = null;
            remote.delete(track);
            peer.removeEventListener("connectionstatechange", onConnection);
        };
        const onConnection = () => {
            if (peer.connectionState === "closed" || peer.connectionState === "failed") detach();
        };
        remote.set(track, detach);
        peer.addEventListener("connectionstatechange", onConnection);
        track.addEventListener("ended", detach, { once: true });
    }

    const NativePeer = window.RTCPeerConnection;
    window.RTCPeerConnection = new Proxy(NativePeer, {
        construct(target, args, newTarget) {
            const peer = Reflect.construct(target, args, newTarget);
            peers.add(peer);
            peer.addEventListener("track", ({ track }) => attachRemote(track, peer));
            peer.addEventListener("connectionstatechange", () => {
                if (peer.connectionState === "closed") peers.delete(peer);
            });
            return peer;
        },
    });

    window.meetingMedia = {
        async ready() {
            await frames;
        },
        async startFileMicrophone() {
            if (!config.fileMicrophone || fileInput) throw new Error("Недоступен WAV-микрофон");
            startAudio();
            await audio.resume();
            // Preview uses the silent virtual track. Start reading the native WAV only in the call.
            const stream = await originalGetUserMedia({audio: {
                echoCancellation: false, noiseSuppression: false, autoGainControl: false
            }});
            fileInput = audio.createMediaStreamSource(stream);
            fileInput.connect(analyser);
        },
        async capture(enabled) {
            capturing = enabled;
            if (enabled) {
                startAudio();
                await audio.resume();
            } else {
                await bridge;
            }
        },
        status() {
            const connected = [...peers].filter(peer => peer.connectionState === "connected");
            const senders = connected.flatMap(peer => peer.getSenders())
                .filter(({ track }) => track?.enabled && track.readyState === "live")
                .map(sender => sender.track.id);
            return {
                connected: connected.length,
                remote: remote.size,
                sendingAudio: senders.some(id => microphoneTracks.has(id)),
                sendingVideo: senders.some(id => cameraTracks.has(id)),
                quietMs: performance.now() - lastVoice,
                error: bridgeError
            };
        },
        async speak(encoded) {
            startAudio();
            await audio.resume();
            const clip = await audio.decodeAudioData(unpack(encoded).buffer);
            if (playing) throw new Error("Реплика уже воспроизводится");
            const source = audio.createBufferSource();
            source.buffer = clip;
            source.connect(analyser);
            playing = true;
            try {
                await new Promise(resolve => {
                    source.onended = resolve;
                    source.start();
                });
            } finally {
                playing = false;
                source.disconnect();
            }
        }
    };
}
