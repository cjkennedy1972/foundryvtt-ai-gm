// Only a new public GM message can cue a scene. Reopening chat never replays it.
const kinds = new Set(["arrival", "memory", "dream", "vision"]);
export function cueFor(message, scene, world) {
  const cue = message.flags?.["aigm-control-panel"]?.cinematic;
  if (!message.author?.isGM || message.whisper?.length || message.blind ||
      !cue || !kinds.has(cue.kind) || !scene || cue.scene !== scene) return null;
  return {kind: cue.kind, src: `ai-gm-cinematic/${world}/${scene}/${cue.kind}.mp4`};
}

export function registerCinematics() {
  let close = null;
  const stop = () => close?.();
  Hooks.on("canvasTearDown", stop);
  Hooks.on("combatStart", stop);
  Hooks.on("createChatMessage", (message) => {
    const cue = cueFor(message, canvas.scene?.id, game.world.id);
    if (!cue || game.combat?.started || !game.settings.get("aigm-control-panel", "cinematics")) return;
    stop();
    const stage = document.createElement("section");
    stage.className = "aigm-shot";
    stage.dataset.kind = cue.kind;
    stage.setAttribute("aria-label", cue.kind);
    const caption = document.createElement("p");
    const doc = new DOMParser().parseFromString(message.content, "text/html");
    const text = doc.body.textContent.trim();
    caption.textContent = text.length > 230 ? text.slice(0, 227) + "…" : text;
    const skip = document.createElement("button");
    skip.textContent = "Skip  ·  Esc";
    const video = document.createElement("video");
    video.muted = true;
    video.playsInline = true;
    const escape = (event) => { if (event.key === "Escape") finish(); };
    const finish = () => {
      if (close !== finish) return;
      close = null;
      clearTimeout(timer);
      document.removeEventListener("keydown", escape);
      video.pause();
      stage.remove();
    };
    close = finish;
    // Give slow clients time to buffer before starting the playback watchdog.
    let timer = setTimeout(finish, 15000);
    const arm = (ms) => {
      if (close !== finish) return;
      clearTimeout(timer);
      timer = setTimeout(finish, ms);
    };
    const captionOnly = () => {
      video.remove();
      arm(9000);
    };
    skip.onclick = finish;
    document.addEventListener("keydown", escape);
    stage.append(video, caption, skip);
    document.body.append(stage);
    if (!matchMedia("(prefers-reduced-motion: reduce)").matches) {
      video.src = cue.src;
      video.onended = finish;
      video.onplaying = () => arm(12000);
      video.play().catch(captionOnly);
    } else captionOnly();
  });
}
