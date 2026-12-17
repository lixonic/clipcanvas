(() => {
  "use strict";

  const prefersReducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  /* 1. Hero Workspace Switcher (16:9 Landscape <-> 9:16 Portrait) */
  const workspaceTabs = document.querySelectorAll("[data-workspace]");
  const workspacePanels = {
    landscape: document.getElementById("panel-landscape"),
    portrait: document.getElementById("panel-portrait"),
  };
  let activeWorkspace = "landscape";

  function setWorkspace(mode) {
    activeWorkspace = mode;
    workspaceTabs.forEach((btn) => {
      const isSelected = btn.dataset.workspace === mode;
      btn.classList.toggle("is-active", isSelected);
      btn.setAttribute("aria-selected", String(isSelected));
    });
    Object.entries(workspacePanels).forEach(([key, panel]) => {
      if (!panel) return;
      const show = key === mode;
      panel.hidden = !show;
      panel.classList.toggle("is-active", show);
    });
  }

  workspaceTabs.forEach((btn) => {
    btn.addEventListener("click", () => setWorkspace(btn.dataset.workspace));
  });

  /* 2. Distro Install Tabs */
  const installTabs = document.querySelectorAll("[data-install]");
  const installPanels = {
    deb: document.getElementById("install-panel-deb"),
    source: document.getElementById("install-panel-source"),
  };

  installTabs.forEach((btn) => {
    btn.addEventListener("click", () => {
      const mode = btn.dataset.install;
      installTabs.forEach((t) => {
        const active = t.dataset.install === mode;
        t.classList.toggle("is-active", active);
        t.setAttribute("aria-selected", String(active));
      });
      Object.entries(installPanels).forEach(([key, panel]) => {
        if (!panel) return;
        panel.hidden = key !== mode;
        panel.classList.toggle("is-active", key === mode);
      });
    });
  });

  /* 3. Copy-to-Clipboard Buttons */
  async function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return;
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    document.execCommand("copy");
    ta.remove();
  }

  document.querySelectorAll("[data-copy-target]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const target = document.getElementById(btn.dataset.copyTarget);
      if (!target) return;
      const label = btn.querySelector("span");
      const original = label ? label.textContent : "Copy";
      try {
        await copyText(target.textContent.trim());
        btn.classList.add("is-copied");
        if (label) label.textContent = "Copied";
        window.setTimeout(() => {
          btn.classList.remove("is-copied");
          if (label) label.textContent = original;
        }, 1800);
      } catch {
        if (label) label.textContent = "Failed";
      }
    });
  });

  /* 4. Interactive Word-Highlighted Captions Preview (English & Malayalam) */
  const captionDemoLine = document.getElementById("caption-demo-line");
  const langButtons = document.querySelectorAll("[data-caption-lang]");
  const captionSamples = {
    en: ["Light", "over", "the", "valley", "in", "4K", "realtime"],
    ml: ["മലയാളം", "ക്യാപ്ഷനുകൾ", "ഓരോ", "വാക്കും", "ഹൈലൈറ്റ്", "ചെയ്യാം"],
  };
  let captionLang = "en";
  let wordIndex = 3;

  function renderCaptionWords() {
    if (!captionDemoLine) return;
    const words = captionSamples[captionLang] || captionSamples.en;
    captionDemoLine.classList.toggle("is-ml", captionLang === "ml");
    captionDemoLine.innerHTML = words
      .map((word, idx) => `<span class="cap-word${idx === wordIndex % words.length ? " is-spoken" : ""}">${word}</span>`)
      .join("");
  }

  langButtons.forEach((btn) => {
    btn.addEventListener("click", () => {
      captionLang = btn.dataset.captionLang;
      wordIndex = 0;
      langButtons.forEach((b) => b.classList.toggle("is-active", b === btn));
      renderCaptionWords();
    });
  });

  renderCaptionWords();
  if (!prefersReducedMotion) {
    window.setInterval(() => {
      const words = captionSamples[captionLang] || captionSamples.en;
      wordIndex = (wordIndex + 1) % words.length;
      const spans = captionDemoLine ? captionDemoLine.querySelectorAll(".cap-word") : [];
      spans.forEach((span, idx) => span.classList.toggle("is-spoken", idx === wordIndex));
    }, 680);
  }

  /* 5. Full-Size Screenshot Lightbox */
  const lightbox = document.getElementById("lightbox");
  const lightboxImg = document.getElementById("lightbox-img");
  const lightboxCaption = document.getElementById("lightbox-caption");
  const heroZoomBtn = document.getElementById("hero-zoom-btn");

  function openLightbox(src, alt, caption) {
    if (!lightbox || !lightboxImg) return;
    lightboxImg.src = src;
    lightboxImg.alt = alt || "";
    if (lightboxCaption) lightboxCaption.textContent = caption || "";
    lightbox.hidden = false;
    document.body.style.overflow = "hidden";
  }

  function closeLightbox() {
    if (!lightbox) return;
    lightbox.hidden = true;
    document.body.style.overflow = "";
  }

  document.querySelectorAll(".zoomable").forEach((img) => {
    img.addEventListener("click", () => {
      openLightbox(img.dataset.full || img.src, img.alt, img.dataset.caption);
    });
  });

  if (heroZoomBtn) {
    heroZoomBtn.addEventListener("click", () => {
      const panel = workspacePanels[activeWorkspace];
      const img = panel ? panel.querySelector(".zoomable") : null;
      if (img) openLightbox(img.dataset.full || img.src, img.alt, img.dataset.caption);
    });
  }

  document.querySelectorAll("[data-lightbox-close]").forEach((el) => {
    el.addEventListener("click", closeLightbox);
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && lightbox && !lightbox.hidden) {
      closeLightbox();
    }
  });

  /* 6. Instant Visibility (no hidden content flashes) */
  document.querySelectorAll(".reveal").forEach((el) => el.classList.add("is-visible"));
})();
