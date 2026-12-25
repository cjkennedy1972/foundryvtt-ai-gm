// Scan inert templates, keeping secret sections out and preserving the original image index.
export function illustrations(journals, ratings) {
  const rows = [];
  for (const entry of journals) for (const page of entry.pages.contents) {
    const root = document.createElement("template");
    root.innerHTML = page.text?.content || "";
    const images = page.type === "image" ? [page.src] :
      Array.from(root.content.querySelectorAll("img"), (img) => img.closest(".secret") ? null : img.getAttribute("src"));
    images.forEach((src, i) => {
      if (!src || !/\.(webp|png|jpe?g|gif|avif)$/i.test(src)) return;
      try { if (new URL(src, document.baseURI).origin !== location.origin) return; } catch { return; }
      const group = ratings[`${entry.id}/${page.id}/${i}`] || "Unreviewed";
      rows.push({ src, group, label: `${page.name} · ${i + 1}`, entry: entry.name, page: page.id });
    });
  }
  return rows;
}

export async function openHandouts(client) {
  if (!game.user.isGM) return;
  const response = await client.request("/api/scene/handout-ratings?world=" + encodeURIComponent(game.world.id));
  const rows = illustrations(game.journal.contents, response.ok ? response.data ?? {} : {});
  const local = new Set(canvas.scene?.notes.map(n => n.pageId) ?? []);
  const dialog = document.createElement("dialog");
  dialog.className = "aigm-gallery";
  dialog.innerHTML = `<header><strong>Journal handouts</strong><button type="button">Close</button></header>
    <p>GM preview · Sharing sends only the image. Check for map keys and story spoilers.</p>
    <div class="filters"><input type="search" placeholder="Search pages or journals" aria-label="Search journals">
    <select aria-label="Category"></select></div><small></small><div class="cards"></div>`;
  const search = dialog.querySelector("input"), filter = dialog.querySelector("select");
  for (const group of ["On this scene", "All", ...new Set(rows.map(r => r.group))]) filter.add(new Option(group, group));
  if (!rows.some(r => local.has(r.page))) filter.value = "All";
  function draw() {
    const grid = dialog.querySelector(".cards");
    grid.replaceChildren();
    for (const r of rows) {
      if (filter.value === "On this scene" ? !local.has(r.page) : filter.value !== "All" && filter.value !== r.group) continue;
      if (!`${r.label} ${r.entry} ${r.src}`.toLowerCase().includes(search.value.trim().toLowerCase())) continue;
      const card = document.createElement("article");
      const image = new Image();
      image.loading = "lazy";
      image.src = r.src;
      image.alt = r.label;
      const label = document.createElement("span");
      label.textContent = r.group + " · " + r.label;
      const preview = document.createElement("button");
      preview.textContent = "Preview";
      preview.onclick = () => {
        const detail = document.createElement("dialog");
        detail.className = "aigm-gallery aigm-preview";
        const full = new Image();
        const share = document.createElement("button");
        share.disabled = true;
        full.onload = () => { share.disabled = false; };
        full.src = r.src;
        full.alt = r.label;
        share.textContent = "Share with all players";
        share.onclick = async () => {
          if (!game.user.isGM || !window.confirm("Show this image to everyone? " + r.group)) return;
          const pop = new foundry.applications.apps.ImagePopout({src:r.src, window:{title:"Handout"}, showTitle:false});
          await pop.shareImage({showTitle:false});
          detail.close();
        };
        const back = document.createElement("button");
        back.textContent = "Back";
        back.onclick = () => detail.close();
        detail.append(full, back, share);
        detail.onclose = () => detail.remove();
        document.body.append(detail);
        detail.showModal();
      };
      card.append(image, label, preview);
      grid.append(card);
    }
    dialog.querySelector("small").textContent = grid.childElementCount + " images";
  }
  search.oninput = filter.onchange = draw;
  dialog.querySelector("button").onclick = () => dialog.close();
  dialog.onclose = () => dialog.remove();
  document.body.append(dialog);
  draw();
  dialog.showModal();
}
