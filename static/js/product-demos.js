for (const demo of document.querySelectorAll("[data-product-demo]")) {
  const video = demo.querySelector("video");
  const play = demo.querySelector("button");
  video.controls = false;
  play.hidden = false;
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
