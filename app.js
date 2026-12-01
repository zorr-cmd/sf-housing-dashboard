/* SF Housing Hunt - Interactive Map & Photo Aggregator */

const STORAGE_STARRED = "sf_housing_starred_v1";
const STORAGE_DISMISSED = "sf_housing_dismissed_v1";

const state = {
  data: null,
  listings: [],
  filtered: [],
  search: "",
  maxPrice: 5500,
  beds: "all",
  tier: "all",
  sort: "score",
  view: "split",
  chips: new Set(),
  filterByMap: false,
  starred: new Set(loadJson(STORAGE_STARRED, [])),
  dismissed: new Set(loadJson(STORAGE_DISMISSED, [])),
  carouselIndex: new Map(),
  activeId: null,
  lightbox: { listing: null, idx: 0 },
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

function formatPrice(p) {
  const n = Number(p);
  return Number.isFinite(n) && n > 0 ? `$${n.toLocaleString()}` : "Unlisted";
}

function formatShortPrice(p) {
  const n = Number(p);
  if (!Number.isFinite(n) || n <= 0) return "?";
  return `$${(n / 1000).toFixed(1)}k`;
}

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), 2400);
}

function initMap() {
  map = L.map("map", {
    center: [37.769, -122.433],
    zoom: 13,
    zoomControl: true,
  });

  L.tileLayer("https://{s}.basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png", {
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> &copy; <a href="https://carto.com/">CARTO</a>',
    subdomains: "abcd",
    maxZoom: 19,
  }).addTo(map);

  markersLayer = L.layerGroup().addTo(map);

  map.on("moveend", () => {
    if (state.filterByMap) {
      applyFilters(false);
    }
  });
}

function hasFeature(listing, kind) {
  const blob = [
    listing.laundry,
    listing.rent_control,
    listing.parking,
    listing.wfh_fit,
    listing.light_and_character,
    listing.why_ranked_here,
  ]
    .filter(Boolean)
    .join(" ")
    .toLowerCase();

  if (kind === "in_unit_laundry") {
    return /in[\s\-]?unit/.test((listing.laundry || "").toLowerCase());
  }
  if (kind === "rent_control") {
    const rc = (listing.rent_control || "").toLowerCase();
    return rc.includes("yes") || rc.includes("pre-1979") || rc.includes("likely");
  }
  if (kind === "parking") {
    const pk = (listing.parking || "").toLowerCase();
    return pk.includes("included") || pk.includes("garage") || pk.includes("dedicated") || pk.includes("available");
  }
  return blob.includes(kind);
}

function matchesBeds(listing, target) {
  if (target === "all") return true;
  const b = String(listing.beds || "").toLowerCase();
  if (target === "1") return b.startsWith("1") || b.includes("1-2");
  if (target === "2") return b.startsWith("2") || b.includes("1-2");
  return true;
}

function applyFilters(refitMap = false) {
  const q = state.search.trim().toLowerCase();
  const bounds = state.filterByMap && map ? map.getBounds() : null;

  const out = state.listings.filter((item) => {
    const id = item.id;
    const isDismissed = state.dismissed.has(id);
    const showDismissed = state.chips.has("show_dismissed");
    if (isDismissed && !showDismissed) return false;

    if (item.price && Number(item.price) > state.maxPrice) return false;
    if (!matchesBeds(item, state.beds)) return false;

    if (state.tier === "Tier 1" && item.neighborhood_tier !== "Tier 1") return false;
    if (state.tier === "Tier 2" && !["Tier 1", "Tier 2"].includes(item.neighborhood_tier)) return false;

    if (state.chips.has("new_today") && !item.is_new_today) return false;
    if (state.chips.has("price_drop") && item.status !== "PRICE_DROP") return false;
    if (state.chips.has("under_5000") && (!item.price || Number(item.price) >= 5000)) return false;
    if (state.chips.has("under_4500") && (!item.price || Number(item.price) >= 4500)) return false;
    if (state.chips.has("in_unit_laundry") && !hasFeature(item, "in_unit_laundry")) return false;
    if (state.chips.has("rent_control") && !hasFeature(item, "rent_control")) return false;
    if (state.chips.has("parking") && !hasFeature(item, "parking")) return false;
    if (state.chips.has("starred") && !state.starred.has(id)) return false;

    if (q) {
      const hay = [
        item.title,
        item.address,
        item.neighborhood,
        item.why_ranked_here,
        item.watchouts,
        item.laundry,
        item.wfh_fit,
        item.light_and_character,
        (item.urls || []).map((u) => u.source).join(" "),
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      if (!hay.includes(q)) return false;
    }

    if (bounds && item.lat && item.lng) {
      if (!bounds.contains([item.lat, item.lng])) return false;
    }

    return true;
  });

  out.sort((a, b) => {
    if (state.sort === "price_asc") {
      return (Number(a.price) || 99999) - (Number(b.price) || 99999);
    }
    if (state.sort === "newest") {
      const da = String(a.first_seen || a.date || "");
      const db = String(b.first_seen || b.date || "");
      if (db !== da) return db.localeCompare(da);
      return (Number(b.score) || 0) - (Number(a.score) || 0);
    }
    if (state.sort === "sqft_desc") {
      return (Number(b.sqft) || 0) - (Number(a.sqft) || 0);
    }
    // Default: best match (score desc, then price asc)
    const sd = (Number(b.score) || 0) - (Number(a.score) || 0);
    return sd !== 0 ? sd : (Number(a.price) || 99999) - (Number(b.price) || 99999);
  });

  state.filtered = out;
  updateCounts();
  renderCards();
  renderMarkers(refitMap);
}

function updateCounts() {
  document.getElementById("starred-count").textContent = String(state.starred.size);
  document.getElementById("dismissed-count").textContent = String(state.dismissed.size);
  const total = state.listings.length;
  const shown = state.filtered.length;
  document.getElementById("result-count").textContent =
    shown === total ? `${shown} listings` : `Showing ${shown} of ${total}`;
}

function renderCards() {
  const grid = document.getElementById("cards-grid");
  const empty = document.getElementById("empty-state");

  if (state.filtered.length === 0) {
    grid.innerHTML = "";
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");

  grid.innerHTML = state.filtered
    .map((item, idx) => {
      const id = item.id;
      const photos = Array.isArray(item.images) ? item.images.filter(Boolean) : [];
      const photoIdx = state.carouselIndex.get(id) || 0;
      const safeIdx = photos.length ? photoIdx % photos.length : 0;
      const isStarred = state.starred.has(id);
      const isDismissed = state.dismissed.has(id);
      const tierCls =
        item.neighborhood_tier === "Tier 1"
          ? "tier-1"
          : item.neighborhood_tier === "Tier 2"
          ? "tier-2"
          : "tier-3";

      const specs = [
        item.beds ? `${esc(item.beds)} bd` : null,
        item.baths ? `${esc(item.baths)} ba` : null,
        item.sqft ? `${Number(item.sqft).toLocaleString()} sq ft` : null,
      ]
        .filter(Boolean)
        .join(" · ");

      const pills = [];
      if (item.laundry && !/verify/i.test(item.laundry)) {
        const good = /in[\s\-]?unit/i.test(item.laundry);
        pills.push(`<span class="fpill ${good ? "fpill-good" : ""}">${esc(item.laundry)}</span>`);
      }
      if (item.rent_control && !/verify/i.test(item.rent_control)) {
        const good = /yes|pre-1979|likely/i.test(item.rent_control);
        pills.push(`<span class="fpill ${good ? "fpill-good" : ""}">RC: ${esc(item.rent_control)}</span>`);
      }
      if (item.parking && !/verify/i.test(item.parking)) {
        const good = /included|garage|dedicated/i.test(item.parking);
        pills.push(`<span class="fpill ${good ? "fpill-good" : ""}">${esc(item.parking)}</span>`);
      }
      if (item.wfh_fit && !/verify/i.test(item.wfh_fit)) {
        pills.push(`<span class="fpill">${esc(item.wfh_fit)}</span>`);
      }

      const photoHtml = photos.length
        ? `<img src="${esc(photos[safeIdx])}" alt="${esc(item.title || item.address)}" loading="lazy" referrerpolicy="no-referrer" onerror="this.style.display='none'; this.nextElementSibling.classList.remove('hidden');" />
           <div class="carousel-fallback hidden"><span>Photo unavailable</span><small>${esc(item.neighborhood || "San Francisco")}</small></div>`
        : `<div class="carousel-fallback"><span>Open listing to view photos</span><small>${esc(item.neighborhood || "San Francisco")}</small></div>`;

      const navHtml =
        photos.length > 1
          ? `<button type="button" class="carousel-btn carousel-prev" data-action="prev" data-id="${esc(id)}" aria-label="Previous photo">&#8249;</button>
             <button type="button" class="carousel-btn carousel-next" data-action="next" data-id="${esc(id)}" aria-label="Next photo">&#8250;</button>
             <span class="photo-count">${safeIdx + 1} / ${photos.length}</span>`
          : photos.length === 1
          ? `<span class="photo-count">1 photo</span>`
          : "";

      const statusBadge =
        item.status === "PRICE_DROP" && item.price_drop_amount
          ? `<span class="badge badge-drop">-$${Number(item.price_drop_amount).toLocaleString()}</span>`
          : item.is_new_today
          ? `<span class="badge badge-new">NEW</span>`
          : "";

      const linksHtml = (item.urls || [])
        .filter((u) => u && u.url)
        .map(
          (u) =>
            `<a class="source-link" href="${esc(u.url)}" target="_blank" rel="noopener noreferrer">${esc(u.source || "Listing")} &#8599;</a>`
        )
        .join("");

      return `
        <article class="card ${state.activeId === id ? "highlighted" : ""} ${isDismissed ? "dismissed" : ""}" data-id="${esc(id)}">
          <div class="carousel" data-action="lightbox" data-id="${esc(id)}">
            ${photoHtml}
            ${navHtml}
            <div class="card-badges">
              <span class="badge badge-score">#${idx + 1} · ${esc(item.score)}/100</span>
              ${statusBadge}
            </div>
            <div class="card-actions-overlay">
              <button type="button" class="icon-btn ${isStarred ? "starred" : ""}" data-action="star" data-id="${esc(id)}" title="${isStarred ? "Unstar" : "Star favorite"}" aria-label="Star listing">
                ${isStarred ? "&#9733;" : "&#9734;"}
              </button>
              <button type="button" class="icon-btn ${isDismissed ? "dismissed-btn" : ""}" data-action="dismiss" data-id="${esc(id)}" title="${isDismissed ? "Restore" : "Dismiss listing"}" aria-label="Dismiss listing">
                &times;
              </button>
            </div>
          </div>

          <div class="card-body">
            <div class="price-row">
              <div><span class="price-main">${formatPrice(item.price)}</span><span class="price-unit">/mo</span></div>
              <div class="specs-inline">${specs}</div>
            </div>

            <div class="title-row">
              <button type="button" class="address-btn" data-action="locate" data-id="${esc(id)}">${esc(item.address || item.title)}</button>
            </div>

            <div class="hood-row">
              <span class="tier-tag ${tierCls}">${esc(item.neighborhood_tier || "SF")}</span>
              <span>${esc(item.neighborhood || "San Francisco")}</span>
              ${item.first_seen ? `<span>&middot; Found ${esc(item.first_seen)}</span>` : ""}
            </div>

            ${pills.length ? `<div class="feature-pills">${pills.join("")}</div>` : ""}

            ${item.why_ranked_here ? `<p class="summary-text">${esc(item.why_ranked_here)}</p>` : ""}

            ${item.watchouts ? `<div class="watchout-box"><strong>Watchout:</strong> ${esc(item.watchouts)}</div>` : ""}

            <div class="card-footer">
              <div class="source-links">${linksHtml}</div>
              ${item.lat && item.lng ? `<button type="button" class="locate-btn" data-action="locate" data-id="${esc(id)}">Map</button>` : ""}
            </div>
          </div>
        </article>
      `;
    })
    .join("");
}

function createPinIcon(item, isActive) {
  const tierCls =
    item.neighborhood_tier === "Tier 1"
      ? "t1"
      : item.neighborhood_tier === "Tier 2"
      ? "t2"
      : "t3";
  const starCls = state.starred.has(item.id) ? "starred-pin" : "";
  const actCls = isActive ? "active-pin" : "";
  return L.divIcon({
    className: "",
    html: `<div class="price-pin ${tierCls} ${starCls} ${actCls}">${formatShortPrice(item.price)}</div>`,
    iconSize: [52, 24],
    iconAnchor: [26, 12],
  });
}

function renderMarkers(refit = false) {
  if (!map || !markersLayer) return;
  markersLayer.clearLayers();
  markersById.clear();

  const coords = [];
  state.filtered.forEach((item) => {
    if (!item.lat || !item.lng) return;
    const pos = [Number(item.lat), Number(item.lng)];
    coords.push(pos);

    const marker = L.marker(pos, {
      icon: createPinIcon(item, state.activeId === item.id),
      zIndexOffset: state.activeId === item.id ? 900 : item.neighborhood_tier === "Tier 1" ? 300 : 100,
    });

    const firstImg = item.images && item.images.length ? item.images[0] : "";
    const firstUrl = item.urls && item.urls.length ? item.urls[0].url : "";
    const popupHtml = `
      <div class="popup-card">
        ${firstImg ? `<img src="${esc(firstImg)}" referrerpolicy="no-referrer" alt="" />` : ""}
        <div class="popup-price">${formatPrice(item.price)}/mo &middot; ${esc(item.score)}/100</div>
        <div class="popup-addr">${esc(item.address || item.title)}</div>
        <div class="popup-meta">${esc(item.neighborhood || "")} &middot; ${esc(item.beds || "?")}bd / ${esc(item.baths || "?")}ba${item.sqft ? " · " + item.sqft + " sq ft" : ""}</div>
        ${firstUrl ? `<a class="popup-link" href="${esc(firstUrl)}" target="_blank" rel="noopener noreferrer">Open Listing &#8599;</a>` : ""}
      </div>
    `;
    marker.bindPopup(popupHtml, { maxWidth: 250 });
    marker.on("click", () => selectListing(item.id, true));

    marker.addTo(markersLayer);
    markersById.set(item.id, { marker, item });
  });

  if (refit && coords.length > 0 && !state.filterByMap) {
    map.fitBounds(coords, { padding: [36, 36], maxZoom: 15 });
  }
}

function setActivePin(id) {
  if (state.activeId && markersById.has(state.activeId)) {
    const prev = markersById.get(state.activeId);
    prev.marker.setIcon(createPinIcon(prev.item, false));
    prev.marker.setZIndexOffset(prev.item.neighborhood_tier === "Tier 1" ? 300 : 100);
  }
  state.activeId = id;
  if (id && markersById.has(id)) {
    const cur = markersById.get(id);
    cur.marker.setIcon(createPinIcon(cur.item, true));
    cur.marker.setZIndexOffset(1000);
  }
}

function selectListing(id, scrollCard = false) {
  setActivePin(id);
  document.querySelectorAll(".card.highlighted").forEach((el) => el.classList.remove("highlighted"));
  const card = document.querySelector(`.card[data-id="${CSS.escape(id)}"]`);
  if (card) {
    card.classList.add("highlighted");
    if (scrollCard) {
      card.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }
}

function locateOnMap(id) {
  const entry = markersById.get(id);
  if (!entry || !map) return;
  if (state.view === "list") {
    setView("split");
  }
  selectListing(id, false);
  map.setView(entry.marker.getLatLng(), Math.max(map.getZoom(), 15), { animate: true });
  entry.marker.openPopup();
}

function stepCarousel(id, delta) {
  const item = state.listings.find((l) => l.id === id);
  if (!item || !item.images || item.images.length <= 1) return;
  const cur = state.carouselIndex.get(id) || 0;
  const next = (cur + delta + item.images.length) % item.images.length;
  state.carouselIndex.set(id, next);

  const card = document.querySelector(`.card[data-id="${CSS.escape(id)}"]`);
  if (!card) return;
  const img = card.querySelector(".carousel img");
  const counter = card.querySelector(".photo-count");
  if (img) {
    img.style.display = "block";
    img.src = item.images[next];
    const fb = card.querySelector(".carousel-fallback");
    if (fb) fb.classList.add("hidden");
  }
  if (counter) counter.textContent = `${next + 1} / ${item.images.length}`;
}

function openLightbox(id) {
  const item = state.listings.find((l) => l.id === id);
  if (!item || !item.images || item.images.length === 0) return;
  state.lightbox.listing = item;
  state.lightbox.idx = state.carouselIndex.get(id) || 0;
  renderLightbox();
  document.getElementById("lightbox").classList.remove("hidden");
}

function renderLightbox() {
  const { listing, idx } = state.lightbox;
  if (!listing) return;
  const photos = listing.images;
  const safeIdx = ((idx % photos.length) + photos.length) % photos.length;
  state.lightbox.idx = safeIdx;

  document.getElementById("lb-img").src = photos[safeIdx];
  document.getElementById("lb-title").textContent = `${listing.address || listing.title} - ${formatPrice(listing.price)}/mo`;
  document.getElementById("lb-counter").textContent = `${safeIdx + 1} / ${photos.length}`;

  const thumbs = document.getElementById("lb-thumbs");
  thumbs.innerHTML = photos
    .map(
      (src, i) =>
        `<img class="lb-thumb ${i === safeIdx ? "active" : ""}" src="${esc(src)}" data-idx="${i}" referrerpolicy="no-referrer" alt="" />`
    )
    .join("");
}

function closeLightbox() {
  document.getElementById("lightbox").classList.add("hidden");
  state.lightbox.listing = null;
}

function setView(view) {
  state.view = view;
  const ws = document.getElementById("workspace");
  ws.classList.remove("view-split", "view-list", "view-map");
  ws.classList.add(`view-${view}`);
  document.querySelectorAll("#view-toggle .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === view);
  });
  if (map && view !== "list") {
    setTimeout(() => map.invalidateSize(), 120);
  }
}

function resetAllFilters() {
  state.search = "";
  state.maxPrice = 5500;
  state.beds = "all";
  state.tier = "all";
  state.sort = "score";
  state.chips.clear();
  state.filterByMap = false;

  document.getElementById("search-input").value = "";
  document.getElementById("price-slider").value = "5500";
  document.getElementById("price-label").textContent = "$5,500";
  document.getElementById("tier-select").value = "all";
  document.getElementById("sort-select").value = "score";
  document.getElementById("map-bounds-checkbox").checked = false;
  document.querySelectorAll("#beds-filter .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.beds === "all"));
  document.querySelectorAll("#quick-chips .chip").forEach((c) => c.classList.remove("active"));

  applyFilters(true);
}

function bindEvents() {
  document.getElementById("search-input").addEventListener("input", (e) => {
    state.search = e.target.value;
    applyFilters(false);
  });

  document.getElementById("price-slider").addEventListener("input", (e) => {
    state.maxPrice = Number(e.target.value);
    document.getElementById("price-label").textContent = `$${state.maxPrice.toLocaleString()}`;
    applyFilters(false);
  });

  document.getElementById("beds-filter").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg-btn");
    if (!btn) return;
    state.beds = btn.dataset.beds;
    document.querySelectorAll("#beds-filter .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
    applyFilters(false);
  });

  document.getElementById("tier-select").addEventListener("change", (e) => {
    state.tier = e.target.value;
    applyFilters(false);
  });

  document.getElementById("sort-select").addEventListener("change", (e) => {
    state.sort = e.target.value;
    applyFilters(false);
  });

  document.getElementById("view-toggle").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg-btn");
    if (!btn) return;
    setView(btn.dataset.view);
  });

  document.getElementById("quick-chips").addEventListener("click", (e) => {
    const chip = e.target.closest(".chip");
    if (!chip) return;
    const key = chip.dataset.chip;
    if (state.chips.has(key)) {
      state.chips.delete(key);
      chip.classList.remove("active");
    } else {
      state.chips.add(key);
      chip.classList.add("active");
    }
    applyFilters(false);
  });

  document.getElementById("map-bounds-checkbox").addEventListener("change", (e) => {
    state.filterByMap = e.target.checked;
    applyFilters(false);
  });

  document.getElementById("fit-bounds-btn").addEventListener("click", () => {
    state.filterByMap = false;
    document.getElementById("map-bounds-checkbox").checked = false;
    applyFilters(true);
  });

  document.getElementById("reset-filters-btn").addEventListener("click", resetAllFilters);
  document.getElementById("empty-reset-btn").addEventListener("click", resetAllFilters);

  document.getElementById("copy-starred-btn").addEventListener("click", async () => {
    const favs = state.listings.filter((l) => state.starred.has(l.id));
    if (!favs.length) {
      showToast("No starred listings yet");
      return;
    }
    const text = favs
      .map((l) => {
        const link = l.urls && l.urls[0] ? l.urls[0].url : "";
        return `${l.address || l.title} (${formatPrice(l.price)}/mo, ${l.beds || "?"}bd, ${l.neighborhood}) - ${link}`;
      })
      .join("\n");
    try {
      await navigator.clipboard.writeText(text);
      showToast(`Copied ${favs.length} starred listing${favs.length > 1 ? "s" : ""}`);
    } catch {
      showToast("Clipboard permission denied");
    }
  });

  // Delegated card interactions
  const grid = document.getElementById("cards-grid");
  grid.addEventListener("click", (e) => {
    const target = e.target.closest("[data-action]");
    if (!target) return;
    const action = target.dataset.action;
    const id = target.dataset.id;

    if (action === "prev") {
      e.stopPropagation();
      stepCarousel(id, -1);
    } else if (action === "next") {
      e.stopPropagation();
      stepCarousel(id, 1);
    } else if (action === "star") {
      e.stopPropagation();
      if (state.starred.has(id)) {
        state.starred.delete(id);
        showToast("Removed star");
      } else {
        state.starred.add(id);
        state.dismissed.delete(id);
        saveSet(STORAGE_DISMISSED, state.dismissed);
        showToast("Starred favorite");
      }
      saveSet(STORAGE_STARRED, state.starred);
      applyFilters(false);
    } else if (action === "dismiss") {
      e.stopPropagation();
      if (state.dismissed.has(id)) {
        state.dismissed.delete(id);
        showToast("Restored listing");
      } else {
        state.dismissed.add(id);
        state.starred.delete(id);
        saveSet(STORAGE_STARRED, state.starred);
        showToast("Dismissed listing");
      }
      saveSet(STORAGE_DISMISSED, state.dismissed);
      applyFilters(false);
    } else if (action === "locate") {
      e.stopPropagation();
      locateOnMap(id);
    } else if (action === "lightbox") {
      openLightbox(id);
    }
  });

  grid.addEventListener("mouseover", (e) => {
    const card = e.target.closest(".card[data-id]");
    if (card && card.dataset.id !== state.activeId) {
      setActivePin(card.dataset.id);
    }
  });

  // Lightbox controls
  document.getElementById("lb-close").addEventListener("click", closeLightbox);
  document.getElementById("lb-prev").addEventListener("click", () => {
    state.lightbox.idx -= 1;
    renderLightbox();
  });
  document.getElementById("lb-next").addEventListener("click", () => {
    state.lightbox.idx += 1;
    renderLightbox();
  });
  document.getElementById("lb-thumbs").addEventListener("click", (e) => {
    const t = e.target.closest(".lb-thumb");
    if (!t) return;
    state.lightbox.idx = Number(t.dataset.idx);
    renderLightbox();
  });
  document.getElementById("lightbox").addEventListener("click", (e) => {
    if (e.target.id === "lightbox") closeLightbox();
  });
  document.addEventListener("keydown", (e) => {
    if (!state.lightbox.listing) return;
    if (e.key === "Escape") closeLightbox();
    if (e.key === "ArrowLeft") {
      state.lightbox.idx -= 1;
      renderLightbox();
    }
    if (e.key === "ArrowRight") {
      state.lightbox.idx += 1;
      renderLightbox();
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
    state.data = payload;
    state.listings = (payload.listings || []).map((item, i) => ({
      ...item,
      id: item.dedup_key || item.id || `listing_${i}`,
    }));

    const meta = document.getElementById("freshness-meta");
    const updated = payload.updated_date || payload.date || "Today";
    const sources = payload.sources_scanned || 41;
    meta.textContent = `Updated ${updated} · ${sources} SF sources`;

    if (payload.headline) {
      const banner = document.getElementById("headline-banner");
      banner.innerHTML = `<div><strong>Latest scan (${esc(updated)})</strong> ${esc(payload.headline)}</div>`;
      banner.classList.remove("hidden");
    }

    applyFilters(true);
  } catch (err) {
    document.getElementById("freshness-meta").textContent = "Failed to load listings";
    document.getElementById("cards-grid").innerHTML = `<div class="empty-state"><h2>Could not load listings data</h2><p>${esc(err.message)}</p></div>`;
  }
}

boot();
