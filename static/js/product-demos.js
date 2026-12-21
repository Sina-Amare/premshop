const demos = [...document.querySelectorAll("[data-product-demo]")];
const videos = demos
  .map((demo) => demo.querySelector("video"))
  .filter(Boolean);

for (const demo of demos) {
  const video = demo.querySelector("video");
  const play = demo.querySelector("button");
  if (!video || !play) continue;
  video.controls = false;
  play.hidden = false;
  video.addEventListener("play", () => {
    for (const other of videos) {
      if (other !== video && !other.paused) {
        other.pause();
      }
    }
  });
  play.addEventListener("click", () => {
    demo.dataset.playing = "true";
    video.controls = true;
    play.hidden = true;
    video.focus();
    video.play().catch(() => {
      // The native controls can retry playback after a browser or network error.
    });
  });
}
