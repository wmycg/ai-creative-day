// UE_EPIC_SDK points to a self-contained ESM bundle from the same Epic
// Pixel Streaming Infrastructure release as the GPU node's signalling server.
import { Config, PixelStreaming } from '/epic-sdk.js';

export function createPlayer({ element, url, onStatus, video }) {
  // The Epic frontend owns its video element and registers input on it.
  video?.remove();
  const config = new Config({ useUrlParams: false, initialSettings: {
    ss: url, AutoConnect: false, AutoPlayVideo: true, StartVideoMuted: true,
    WaitForStreamer: true, MaxReconnectAttempts: 0,
    KeyboardInput: true, MouseInput: true,
  } });
  const player = new PixelStreaming(config, { videoElementParent: element });
  const events = {
    webRtcConnecting: 'connecting', webRtcConnected: 'connected',
    webRtcDisconnected: 'disconnected', webRtcFailed: 'error',
    playStream: 'playing', videoInitialized: 'playing',
  };
  const listeners = Object.entries(events).map(([event, status]) => [event, () => onStatus(status)]);
  for (const [event, listener] of listeners) player.addEventListener(event, listener);

  const audio = document.createElement('button');
  audio.type = 'button';
  audio.textContent = '开启声音';
  audio.style.cssText = 'position:absolute;right:.75rem;bottom:.75rem;z-index:2';
  audio.addEventListener('click', async () => {
    const stream = element.querySelector('video');
    if (!stream) return;
    stream.muted = !stream.muted;
    try { await stream.play(); }
    catch { stream.muted = true; }
    audio.textContent = stream.muted ? '开启声音' : '静音';
  });
  element.append(audio);

  function destroy() {
    for (const [event, listener] of listeners) player.removeEventListener(event, listener);
    player.disconnect();
    element.replaceChildren();
  }
  try {
    onStatus('connecting');
    player.connect();
  } catch (error) {
    destroy();
    throw error;
  }
  return { destroy };
}
