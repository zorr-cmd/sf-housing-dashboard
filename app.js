/* SF Housing - Photo-first aggregator with synced Leaflet map */

const STORAGE_SAVED = "sf_housing_starred_v1";
const STORAGE_HIDDEN = "sf_housing_dismissed_v1";

const state = {
  meta: {},
  listings: [],
  filtered: [],
  search: "",
  maxPrice: 5500,
  beds: "all",
  tier: "all",
  sort: "score",
  view: "split",
  savedOnly: false,
  flags: new Set(),
  filterByMap: false,
  saved: new Set(loadJson(STORAGE_SAVED, [])),
  hidden: new Set(loadJson(STORAGE_HIDDEN, [])),
  photoIdx: new Map(),
  activeId: null,
  drawerId: null,
  drawerPhotoIdx: 0,
};

let map = null;
let markersLayer = null;
const markersById = new Map();

function loadJson(key, fallback) {
  try {
    const raw = localStorage.getItem(key);
    return raw ? JSON.parse(raw) : fallback;
  } catch {
    return fallback;
  }
}

function saveSet(key, setObj) {
  try {
    localStorage.setItem(key, JSON.stringify(Array.from(setObj)));
  } catch {}
}

function esc(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function fmtPrice(p) {
  const n = Number(p);
  return Number.isFinite(n) && n > 0 ? `$${n.toLocaleString()}` : "Unlisted";
}

function fmtPinPrice(p) {
  const n = Number(p);
  if (!Number.isFinite(n) || n <= 0) return "?";
  return `$${n.toLocaleString()}`;
}

function shortAddress(addr) {
  return String(addr || "")
    .replace(/,?\s*San Francisco,?\s*CA\s*\d{0,5}/i, "")
    .trim();
}

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), 2200);
}

function initMap() {
  map = L.map("map", {
    center: [37.770, -122.437],
    zoom: 13,
    zoomControl: true,
    preferCanvas: false,
  });

  const primaryTiles = L.tileLayer(
    "https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}",
    {
      attribution: "Tiles &copy; Esri",
      maxZoom: 19,
    }
  );

  let tileErrors = 0;
  let switchedToFallback = false;
  primaryTiles.on("tileerror", () => {
    tileErrors += 1;
    if (tileErrors >= 4 && !switchedToFallback) {
      switchedToFallback = true;
      map.removeLayer(primaryTiles);
      L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
        attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
        maxZoom: 19,
      }).addTo(map);
    }
  });
  primaryTiles.addTo(map);

  markersLayer = L.layerGroup().addTo(map);

  map.on("moveend", () => {
    if (state.filterByMap) applyFilters(false);
  });

  const mapEl = document.getElementById("map");
  if (typeof ResizeObserver !== "undefined") {
    new ResizeObserver(() => {
      if (map) map.invalidateSize(false);
    }).observe(mapEl);
  }
}

function checkFeature(item, flag) {
  if (flag === "in_unit_laundry") return /in[\s\-]?unit/i.test(item.laundry || "");
  if (flag === "rent_control") return /yes|pre-1979|likely/i.test(item.rent_control || "");
  if (flag === "parking") return /included|garage|dedicated|available/i.test(item.parking || "");
  return false;
}

function matchesBeds(item, target) {
  if (target === "all") return true;
  const b = String(item.beds || "").toLowerCase();
  if (target === "1") return b.startsWith("1") || b.includes("1-2");
  if (target === "2") return b.startsWith("2") || b.includes("1-2");
  return true;
}

function conciseCardNote(item) {
  const parts = [];
  if (item.status === "PRICE_DROP" && item.price_drop_amount) {
    parts.push(`Price drop -$${Number(item.price_drop_amount).toLocaleString()}`);
  }
  const blob = `${item.wfh_fit || ""} ${item.why_ranked_here || ""} ${item.light_and_character || ""}`;
  if (/in[\s\-]?unit/i.test(item.laundry || "")) parts.push("In-unit W/D");
  if (/garage|included|available/i.test(item.parking || "")) parts.push("Parking avail");
  if (/walk-in|closet/i.test(blob)) parts.push("Big closets");
  if (/top floor|bright|sunlit|hardwood/i.test(blob)) parts.push("Bright, hardwood");
  if (parts.length < 2 && /yes|pre-1979|likely/i.test(item.rent_control || "")) parts.push("Rent controlled");
  if (parts.length === 0 && /on-site|shared|building/i.test(item.laundry || "")) parts.push("On-site laundry");
  return parts.slice(0, 2).join(" · ");
}

function applyFilters(refitMap = false) {
  const q = state.search.trim().toLowerCase();
  const bounds = state.filterByMap && map ? map.getBounds() : null;
  const showHidden = state.flags.has("show_dismissed");

  const out = state.listings.filter((item) => {
    const id = item.id;
    if (state.hidden.has(id) && !showHidden) return false;
    if (state.savedOnly && !state.saved.has(id)) return false;

    if (item.price && Number(item.price) > state.maxPrice) return false;
    if (!matchesBeds(item, state.beds)) return false;

    if (state.tier === "Tier 1" && item.neighborhood_tier !== "Tier 1") return false;
    if (state.tier === "Tier 2" && !["Tier 1", "Tier 2"].includes(item.neighborhood_tier)) return false;

    if (state.flags.has("new_today") && !item.is_new_today) return false;
    if (state.flags.has("price_drop") && item.status !== "PRICE_DROP") return false;
    if (state.flags.has("in_unit_laundry") && !checkFeature(item, "in_unit_laundry")) return false;
    if (state.flags.has("rent_control") && !checkFeature(item, "rent_control")) return false;
    if (state.flags.has("parking") && !checkFeature(item, "parking")) return false;

    if (q) {
      const hay = [
        item.address,
        item.neighborhood,
        item.title,
        item.laundry,
        item.parking,
        item.wfh_fit,
        item.why_ranked_here,
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      if (!hay.includes(q)) return false;
    }

    if (bounds && item.lat && item.lng && !bounds.contains([item.lat, item.lng])) {
      return false;
    }

    return true;
  });

  out.sort((a, b) => {
    if (state.sort === "price_asc") return (Number(a.price) || 99999) - (Number(b.price) || 99999);
    if (state.sort === "newest") {
      const d = String(b.first_seen || "").localeCompare(String(a.first_seen || ""));
      return d !== 0 ? d : (Number(b.score) || 0) - (Number(a.score) || 0);
    }
    if (state.sort === "sqft_desc") return (Number(b.sqft) || 0) - (Number(a.sqft) || 0);
    const sd = (Number(b.score) || 0) - (Number(a.score) || 0);
    return sd !== 0 ? sd : (Number(a.price) || 99999) - (Number(b.price) || 99999);
  });

  state.filtered = out;
  updateHeaderCounts();
  renderCards();
  renderMarkers(refitMap);
}

function updateHeaderCounts() {
  const savedCount = state.saved.size;
  const savedBadge = document.getElementById("starred-count");
  savedBadge.textContent = savedCount ? `(${savedCount})` : "";
  savedBadge.classList.toggle("hidden", savedCount === 0);

  document.getElementById("dismissed-count").textContent = String(state.hidden.size);
  document.getElementById("copy-starred-btn").classList.toggle("hidden", savedCount === 0);

  let extraFilters = state.flags.size;
  if (state.tier !== "all") extraFilters += 1;
  if (state.sort !== "score") extraFilters += 1;
  const fc = document.getElementById("filters-count");
  fc.textContent = extraFilters ? `(${extraFilters})` : "";
  fc.classList.toggle("hidden", extraFilters === 0);
  document.getElementById("filters-btn").classList.toggle("has-active", extraFilters > 0);

  const updated = state.meta.updated_date ? ` · Updated ${state.meta.updated_date}` : "";
  document.getElementById("result-summary").textContent =
    `${state.filtered.length} apartment${state.filtered.length === 1 ? "" : "s"}${updated}`;
}

function renderCards() {
  const grid = document.getElementById("cards-grid");
  const empty = document.getElementById("empty-state");

  if (!state.filtered.length) {
    grid.innerHTML = "";
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");

  grid.innerHTML = state.filtered
    .map((item, idx) => {
      const id = item.id;
      const photos = Array.isArray(item.images) ? item.images.filter(Boolean) : [];
      const curIdx = photos.length ? (state.photoIdx.get(id) || 0) % photos.length : 0;
      const isSaved = state.saved.has(id);
      const isHidden = state.hidden.has(id);
      const primaryLink = item.urls && item.urls[0] ? item.urls[0] : null;

      const specs = [
        item.beds ? `${esc(item.beds)} bd` : null,
        item.baths ? `${esc(item.baths)} ba` : null,
        item.sqft ? `${Number(item.sqft).toLocaleString()} sf` : null,
      ]
        .filter(Boolean)
        .join(" · ");

      const loadingAttr = idx < 8 ? "eager" : "lazy";
      const photoHtml = photos.length
        ? `<img src="${esc(photos[curIdx])}" alt="${esc(shortAddress(item.address))}" loading="${loadingAttr}" referrerpolicy="no-referrer" onerror="this.style.display='none';this.nextElementSibling.classList.remove('hidden');" />
           <div class="photo-empty hidden">Photo unavailable</div>`
        : `<div class="photo-empty">No photos</div>`;

      const dotsCount = Math.min(photos.length, 5);
      const dotsHtml =
        photos.length > 1
          ? `<button type="button" class="photo-arrow photo-prev" data-action="prev" data-id="${esc(id)}" aria-label="Previous photo">&#8249;</button>
             <button type="button" class="photo-arrow photo-next" data-action="next" data-id="${esc(id)}" aria-label="Next photo">&#8250;</button>
             <div class="photo-dots">${Array.from({ length: dotsCount }, (_, i) => `<span class="photo-dot ${i === (curIdx % dotsCount) ? "active" : ""}"></span>`).join("")}</div>`
          : "";

      const note = conciseCardNote(item);

      return `
        <article class="card ${state.activeId === id ? "is-selected" : ""} ${isHidden ? "is-hidden-item" : ""}" data-id="${esc(id)}">
          <div class="photo-frame">
            ${photoHtml}
            ${dotsHtml}
            <div class="card-tools">
              <button type="button" class="tool-icon ${isSaved ? "is-saved" : ""}" data-action="save" data-id="${esc(id)}" aria-label="${isSaved ? "Unsave" : "Save"}" title="${isSaved ? "Unsave" : "Save"}">${isSaved ? "&#9733;" : "&#9734;"}</button>
              <button type="button" class="tool-icon" data-action="hide" data-id="${esc(id)}" aria-label="${isHidden ? "Restore" : "Hide"}" title="${isHidden ? "Restore" : "Hide"}">&times;</button>
            </div>
          </div>
          <div class="card-info">
            <div class="card-line-1">
              <span class="card-price">${fmtPrice(item.price)}</span>
              <span class="card-specs">${specs}</span>
            </div>
            <div class="card-line-2">
              ${esc(shortAddress(item.address) || item.title)} <span class="card-hood">· ${esc(item.neighborhood || "SF")}</span>
            </div>
            <div class="card-line-3">
              <span class="card-note">${esc(note)}</span>
              ${primaryLink ? `<a class="card-ext-link" href="${esc(primaryLink.url)}" target="_blank" rel="noopener noreferrer" data-stop="1">${esc(primaryLink.source)} &#8599;</a>` : ""}
            </div>
          </div>
        </article>
      `;
    })
    .join("");
}

function renderMarkers(refit = false) {
  if (!map || !markersLayer) return;
  markersLayer.clearLayers();
  markersById.clear();

  const coords = [];
  const used = new Map();

  state.filtered.forEach((item) => {
    if (!item.lat || !item.lng) return;
    let lat = Number(item.lat);
    let lng = Number(item.lng);
    // Slightly separate identical coordinates so overlapping SF addresses stay clickable
    const cell = `${lat.toFixed(4)},${lng.toFixed(4)}`;
    const count = used.get(cell) || 0;
    if (count > 0) {
      const angle = count * 1.4;
      lat += Math.cos(angle) * 0.00035;
      lng += Math.sin(angle) * 0.00035;
    }
    used.set(cell, count + 1);
    coords.push([lat, lng]);

    const tierCls = item.neighborhood_tier === "Tier 1" ? "tier-1" : "tier-2";
    const savedCls = state.saved.has(item.id) ? "is-saved" : "";
    const activeCls = state.activeId === item.id ? "is-active" : "";

    const icon = L.divIcon({
      className: "sf-pin-wrap",
      html: `<div class="sf-pin ${tierCls} ${savedCls} ${activeCls}">${fmtPinPrice(item.price)}</div>`,
      iconSize: [64, 26],
      iconAnchor: [32, 13],
    });

    const marker = L.marker([lat, lng], {
      icon,
      zIndexOffset: state.activeId === item.id ? 1000 : item.neighborhood_tier === "Tier 1" ? 200 : 50,
    });

    const img = item.images && item.images.length ? item.images[0] : "";
    const link = item.urls && item.urls[0] ? item.urls[0] : null;
    const popupHtml = `
      <div class="popup-box" data-open-drawer="${esc(item.id)}">
        ${img ? `<img src="${esc(img)}" referrerpolicy="no-referrer" alt="" />` : ""}
        <div class="popup-text">
          <div class="popup-price">${fmtPrice(item.price)} · ${esc(item.beds || "?")} bd</div>
          <div class="popup-addr">${esc(shortAddress(item.address) || item.title)}</div>
          <div class="popup-links">
            <button type="button" data-open-drawer="${esc(item.id)}">Photos &amp; notes</button>
            ${link ? `<a href="${esc(link.url)}" target="_blank" rel="noopener noreferrer">${esc(link.source)} &#8599;</a>` : ""}
          </div>
        </div>
      </div>
    `;

    marker.bindPopup(popupHtml, { closeButton: true, maxWidth: 250 });

    // Never call setIcon() inside click handler - toggle class in place so popup stays open!
    marker.on("click", () => {
      highlightListing(item.id, true);
    });

    marker.addTo(markersLayer);
    markersById.set(item.id, { marker, item });
  });

  if (refit && coords.length > 0 && !state.filterByMap) {
    map.fitBounds(coords, { padding: [36, 36], maxZoom: 15 });
  }
}

function highlightListing(id, scrollCard = false) {
  if (state.activeId && markersById.has(state.activeId)) {
    const prevEntry = markersById.get(state.activeId);
    const prevPin = prevEntry.marker.getElement()?.querySelector(".sf-pin");
    if (prevPin) prevPin.classList.remove("is-active");
    prevEntry.marker.setZIndexOffset(prevEntry.item.neighborhood_tier === "Tier 1" ? 200 : 50);
  }
  state.activeId = id;
  if (id && markersById.has(id)) {
    const curEntry = markersById.get(id);
    const curPin = curEntry.marker.getElement()?.querySelector(".sf-pin");
    if (curPin) curPin.classList.add("is-active");
    curEntry.marker.setZIndexOffset(1000);
  }

  document.querySelectorAll(".card.is-selected").forEach((el) => el.classList.remove("is-selected"));
  if (id) {
    const card = document.querySelector(`.card[data-id="${CSS.escape(id)}"]`);
    if (card) {
      card.classList.add("is-selected");
      if (scrollCard) card.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }
}

function stepCardPhoto(id, delta) {
  const item = state.listings.find((l) => l.id === id);
  if (!item || !item.images || item.images.length <= 1) return;
  const cur = state.photoIdx.get(id) || 0;
  const next = (cur + delta + item.images.length) % item.images.length;
  state.photoIdx.set(id, next);

  const card = document.querySelector(`.card[data-id="${CSS.escape(id)}"]`);
  if (!card) return;
  const img = card.querySelector(".photo-frame img");
  if (img) {
    img.style.display = "block";
    img.src = item.images[next];
    const fb = card.querySelector(".photo-empty");
    if (fb) fb.classList.add("hidden");
  }
  const dots = card.querySelectorAll(".photo-dot");
  if (dots.length) {
    const activeDot = next % dots.length;
    dots.forEach((d, i) => d.classList.toggle("active", i === activeDot));
  }
}

function openDrawer(id) {
  const item = state.listings.find((l) => l.id === id);
  if (!item) return;
  state.drawerId = id;
  state.drawerPhotoIdx = state.photoIdx.get(id) || 0;
  highlightListing(id, false);
  renderDrawer();
  document.getElementById("drawer-backdrop").classList.remove("hidden");
  document.getElementById("detail-drawer").classList.remove("hidden");

  // Pan map subtly to listing without hijacking zoom
  const entry = markersById.get(id);
  if (entry && map && state.view === "split") {
    map.panTo(entry.marker.getLatLng(), { animate: true });
  }
}

function renderDrawer() {
  const item = state.listings.find((l) => l.id === state.drawerId);
  if (!item) return;

  const isSaved = state.saved.has(item.id);
  const isHidden = state.hidden.has(item.id);
  const starBtn = document.getElementById("drawer-star");
  starBtn.textContent = isSaved ? "Saved" : "Save";
  starBtn.setAttribute("aria-pressed", String(isSaved));
  document.getElementById("drawer-hide").textContent = isHidden ? "Restore" : "Hide";

  const photos = Array.isArray(item.images) ? item.images.filter(Boolean) : [];
  const idx = photos.length ? ((state.drawerPhotoIdx % photos.length) + photos.length) % photos.length : 0;
  state.drawerPhotoIdx = idx;

  const specs = [
    item.beds ? `${esc(item.beds)} bd` : null,
    item.baths ? `${esc(item.baths)} ba` : null,
    item.sqft ? `${Number(item.sqft).toLocaleString()} sq ft` : null,
    item.neighborhood || null,
  ]
    .filter(Boolean)
    .join(" · ");

  const links = (item.urls || []).filter((u) => u && u.url);
  const linksHtml = links
    .map((u, i) =>
      `<a class="${i === 0 ? "drawer-primary-link" : "drawer-secondary-link"}" href="${esc(u.url)}" target="_blank" rel="noopener noreferrer">Open on ${esc(u.source)} &#8599;</a>`
    )
    .join("");

  const facts = [
    ["Laundry", item.laundry],
    ["Rent control", item.rent_control],
    ["Parking", item.parking],
    ["Layout", item.wfh_fit],
  ].filter(([, v]) => v && !/^verify/i.test(String(v)));

  const galleryHtml = photos.length
    ? `<div class="gallery-main">
         <img id="drawer-main-img" src="${esc(photos[idx])}" alt="${esc(shortAddress(item.address))}" referrerpolicy="no-referrer" />
         ${photos.length > 1 ? `<button type="button" class="photo-arrow photo-prev" id="d-prev" aria-label="Previous photo">&#8249;</button><button type="button" class="photo-arrow photo-next" id="d-next" aria-label="Next photo">&#8250;</button>` : ""}
         <span class="gallery-count">${idx + 1} / ${photos.length}</span>
       </div>
       ${photos.length > 1 ? `<div class="gallery-strip">${photos.map((p, i) => `<img class="gallery-thumb ${i === idx ? "active" : ""}" src="${esc(p)}" data-thumb="${i}" referrerpolicy="no-referrer" alt="" />`).join("")}</div>` : ""}`
    : "";

  document.getElementById("drawer-body").innerHTML = `
    ${galleryHtml}
    <div class="drawer-price-row">
      <span class="drawer-price">${fmtPrice(item.price)}/mo</span>
      <span class="drawer-score">Match ${esc(item.score)}/100</span>
    </div>
    <h2 class="drawer-address">${esc(shortAddress(item.address) || item.title)}</h2>
    <p class="drawer-sub">${specs}</p>
    <div class="drawer-cta-row">${linksHtml}</div>
    ${item.why_ranked_here ? `<div class="drawer-section"><h2>Summary</h2><p>${esc(item.why_ranked_here)}</p></div>` : ""}
    ${item.watchouts ? `<div class="drawer-section"><h2>Watchout</h2><p>${esc(item.watchouts)}</p></div>` : ""}
    ${facts.length ? `<div class="drawer-section"><h2>Details</h2><ul class="facts-list">${facts.map(([k, v]) => `<li><span class="fact-k">${esc(k)}</span><span class="fact-v">${esc(v)}</span></li>`).join("")}</ul></div>` : ""}
  `;
}

function closeDrawer() {
  state.drawerId = null;
  document.getElementById("drawer-backdrop").classList.add("hidden");
  document.getElementById("detail-drawer").classList.add("hidden");
}

function toggleSave(id) {
  if (state.saved.has(id)) {
    state.saved.delete(id);
    showToast("Removed from saved");
  } else {
    state.saved.add(id);
    state.hidden.delete(id);
    saveSet(STORAGE_HIDDEN, state.hidden);
    showToast("Saved apartment");
  }
  saveSet(STORAGE_SAVED, state.saved);
  applyFilters(false);
  if (state.drawerId === id) renderDrawer();
}

function toggleHide(id) {
  if (state.hidden.has(id)) {
    state.hidden.delete(id);
    showToast("Restored apartment");
  } else {
    state.hidden.add(id);
    state.saved.delete(id);
    saveSet(STORAGE_SAVED, state.saved);
    showToast("Hidden");
    if (state.drawerId === id) closeDrawer();
  }
  saveSet(STORAGE_HIDDEN, state.hidden);
  applyFilters(false);
}

function setView(view) {
  state.view = view;
  const ws = document.getElementById("workspace");
  ws.classList.remove("view-split", "view-list", "view-map");
  ws.classList.add(`view-${view}`);
  document.querySelectorAll("#view-toggle .seg-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === view);
  });
  if (map && view !== "list") {
    setTimeout(() => map.invalidateSize(false), 100);
  }
}

function resetFilters() {
  state.search = "";
  state.maxPrice = 5500;
  state.beds = "all";
  state.tier = "all";
  state.sort = "score";
  state.savedOnly = false;
  state.flags.clear();
  state.filterByMap = false;

  document.getElementById("search-input").value = "";
  document.getElementById("price-select").value = "5500";
  document.getElementById("tier-select").value = "all";
  document.getElementById("sort-select").value = "score";
  document.getElementById("map-bounds-checkbox").checked = false;
  document.getElementById("starred-btn").setAttribute("aria-pressed", "false");
  document.querySelectorAll("#beds-filter .seg-item").forEach((b) => b.classList.toggle("active", b.dataset.beds === "all"));
  document.querySelectorAll('#filters-popover input[type="checkbox"]').forEach((c) => { c.checked = false; });

  applyFilters(true);
}

function bindEvents() {
  document.getElementById("search-input").addEventListener("input", (e) => {
    state.search = e.target.value;
    applyFilters(false);
  });

  document.getElementById("price-select").addEventListener("change", (e) => {
    state.maxPrice = Number(e.target.value);
    applyFilters(false);
  });

  document.getElementById("beds-filter").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg-item");
    if (!btn) return;
    state.beds = btn.dataset.beds;
    document.querySelectorAll("#beds-filter .seg-item").forEach((b) => b.classList.toggle("active", b === btn));
    applyFilters(false);
  });

  document.getElementById("view-toggle").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg-item");
    if (!btn) return;
    setView(btn.dataset.view);
  });

  // Filters popover
  const filtersBtn = document.getElementById("filters-btn");
  const popover = document.getElementById("filters-popover");
  filtersBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    const open = popover.classList.toggle("hidden") === false;
    filtersBtn.setAttribute("aria-expanded", String(open));
  });
  document.getElementById("close-filters-btn").addEventListener("click", () => {
    popover.classList.add("hidden");
    filtersBtn.setAttribute("aria-expanded", "false");
  });
  document.addEventListener("click", (e) => {
    if (!popover.classList.contains("hidden") && !popover.contains(e.target) && e.target !== filtersBtn) {
      popover.classList.add("hidden");
      filtersBtn.setAttribute("aria-expanded", "false");
    }
  });

  document.getElementById("tier-select").addEventListener("change", (e) => {
    state.tier = e.target.value;
    applyFilters(false);
  });
  document.getElementById("sort-select").addEventListener("change", (e) => {
    state.sort = e.target.value;
    applyFilters(false);
  });
  popover.addEventListener("change", (e) => {
    const cb = e.target.closest('input[data-filter]');
    if (!cb) return;
    if (cb.checked) state.flags.add(cb.dataset.filter);
    else state.flags.delete(cb.dataset.filter);
    applyFilters(false);
  });

  document.getElementById("starred-btn").addEventListener("click", () => {
    state.savedOnly = !state.savedOnly;
    document.getElementById("starred-btn").setAttribute("aria-pressed", String(state.savedOnly));
    applyFilters(false);
  });

  document.getElementById("reset-filters-btn").addEventListener("click", resetFilters);
  document.getElementById("empty-reset-btn").addEventListener("click", resetFilters);

  document.getElementById("map-bounds-checkbox").addEventListener("change", (e) => {
    state.filterByMap = e.target.checked;
    applyFilters(false);
  });
  document.getElementById("fit-bounds-btn").addEventListener("click", () => {
    state.filterByMap = false;
    document.getElementById("map-bounds-checkbox").checked = false;
    applyFilters(true);
  });

  document.getElementById("copy-starred-btn").addEventListener("click", async () => {
    const items = state.listings.filter((l) => state.saved.has(l.id));
    if (!items.length) return;
    const text = items
      .map((l) => `${shortAddress(l.address)} (${fmtPrice(l.price)}, ${l.neighborhood}) - ${l.urls?.[0]?.url || ""}`)
      .join("\n");
    try {
      await navigator.clipboard.writeText(text);
      showToast(`Copied ${items.length} saved link${items.length === 1 ? "" : "s"}`);
    } catch {
      showToast("Clipboard unavailable");
    }
  });

  // Card clicks & hover sync
  const grid = document.getElementById("cards-grid");
  grid.addEventListener("click", (e) => {
    if (e.target.closest("[data-stop]")) return;
    const btn = e.target.closest("[data-action]");
    if (btn) {
      e.stopPropagation();
      const { action, id } = btn.dataset;
      if (action === "prev") stepCardPhoto(id, -1);
      else if (action === "next") stepCardPhoto(id, 1);
      else if (action === "save") toggleSave(id);
      else if (action === "hide") toggleHide(id);
      return;
    }
    const card = e.target.closest(".card[data-id]");
    if (card) openDrawer(card.dataset.id);
  });

  grid.addEventListener("mouseover", (e) => {
    const card = e.target.closest(".card[data-id]");
    if (card && card.dataset.id !== state.activeId) {
      highlightListing(card.dataset.id, false);
    }
  });

  // Map popup -> open drawer
  document.getElementById("map").addEventListener("click", (e) => {
    if (e.target.closest("a")) return;
    const trigger = e.target.closest("[data-open-drawer]");
    if (trigger) openDrawer(trigger.dataset.openDrawer);
  });

  // Drawer interactions
  document.getElementById("drawer-close").addEventListener("click", closeDrawer);
  document.getElementById("drawer-backdrop").addEventListener("click", closeDrawer);
  document.getElementById("drawer-star").addEventListener("click", () => {
    if (state.drawerId) toggleSave(state.drawerId);
  });
  document.getElementById("drawer-hide").addEventListener("click", () => {
    if (state.drawerId) toggleHide(state.drawerId);
  });
  document.getElementById("drawer-body").addEventListener("click", (e) => {
    if (e.target.id === "d-prev") {
      state.drawerPhotoIdx -= 1;
      renderDrawer();
    } else if (e.target.id === "d-next") {
      state.drawerPhotoIdx += 1;
      renderDrawer();
    } else if (e.target.dataset.thumb !== undefined) {
      state.drawerPhotoIdx = Number(e.target.dataset.thumb);
      renderDrawer();
    }
  });
  document.addEventListener("keydown", (e) => {
    if (!state.drawerId) return;
    if (e.key === "Escape") closeDrawer();
    if (e.key === "ArrowLeft") {
      state.drawerPhotoIdx -= 1;
      renderDrawer();
    }
    if (e.key === "ArrowRight") {
      state.drawerPhotoIdx += 1;
      renderDrawer();
    }
  });
}

async function boot() {
  initMap();
  bindEvents();

  try {
    const res = await fetch(`data/listings.json?t=${Date.now()}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const payload = await res.json();
    state.meta = payload;
    state.listings = (payload.listings || []).map((item, i) => ({
      ...item,
      id: item.dedup_key || item.id || `listing_${i}`,
    }));
    applyFilters(true);
  } catch (err) {
    document.getElementById("result-summary").textContent = "Could not load listings";
    document.getElementById("cards-grid").innerHTML =
      `<div class="empty-state"><p class="empty-title">${esc(err.message)}</p></div>`;
  }
}

boot();
