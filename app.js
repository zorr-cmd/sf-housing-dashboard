/* SF Housing - Photo-first aggregator with clustered Leaflet map */

const STORAGE_SAVED = "sf_housing_starred_v1";
const STORAGE_HIDDEN = "sf_housing_dismissed_v1";

const state = {
  meta: {},
  listings: [],
  listingById: new Map(),
  filtered: [],
  search: "",
  maxPrice: 5500,
  beds: "all",
  tier: "all",
  neighborhood: "all",
  source: "all",
  sort: "score",
  view: "split",
  newOnly: true,
  savedOnly: false,
  flags: new Set(),
  filterByMap: false,
  saved: new Set(loadJson(STORAGE_SAVED, [])),
  hidden: new Set(loadJson(STORAGE_HIDDEN, [])),
  photoIdx: new Map(),
  failedPhotos: new Map(),
  activeId: null,
  drawerId: null,
  drawerPhotoIdx: 0,
};

let map = null;
let markersLayer = null;
const markersById = new Map();
let activeClusterEl = null;
let activeCardEl = null;
let suppressMapFilter = false;
let suppressMapTimer = null;
let lastHoverX = -1;
let lastHoverY = -1;
let searchTimer = null;

function prefersReducedMotion() {
  return typeof window !== "undefined" &&
    window.matchMedia &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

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

function getPhotos(item) {
  return item && Array.isArray(item.images) ? item.images.filter(Boolean) : [];
}

function getFailedSet(id) {
  let set = state.failedPhotos.get(id);
  if (!set) {
    set = new Set();
    state.failedPhotos.set(id, set);
  }
  return set;
}

function findNextWorkingPhotoIdx(item, startIdx, step = 1, extraTried = null) {
  const photos = getPhotos(item);
  const len = photos.length;
  if (!len) return -1;
  const failed = state.failedPhotos.get(item.id);
  for (let offset = 0; offset < len; offset += 1) {
    const candidate = (((startIdx + offset * step) % len) + len) % len;
    if (failed && failed.has(candidate)) continue;
    if (extraTried && extraTried.has(candidate)) continue;
    return candidate;
  }
  return -1;
}

function getListingSources(item) {
  const sources = [];
  const seen = new Set();
  if (item && Array.isArray(item.urls)) {
    item.urls.forEach((u) => {
      const s = u && u.source ? String(u.source).trim() : "";
      if (s && !seen.has(s)) {
        seen.add(s);
        sources.push(s);
      }
    });
  }
  if (item && item.source) {
    const s = String(item.source).trim();
    if (s && !seen.has(s)) {
      seen.add(s);
      sources.push(s);
    }
  }
  return sources;
}

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), 2200);
}

function createClusterIcon(cluster) {
  const count = cluster.getChildCount();
  const children = cluster.getAllChildMarkers();
  const hasSaved = children.some((m) => m.options && m.options._isSaved);
  const hasTier1 = children.some((m) => m.options && m.options._isTier1);
  const size = count >= 20 ? 38 : count >= 10 ? 34 : 30;
  const cls = hasSaved
    ? "sf-cluster is-saved"
    : hasTier1
      ? "sf-cluster tier-1"
      : "sf-cluster tier-2";
  return L.divIcon({
    html: `<div class="${cls}" style="width:${size}px;height:${size}px">${count}</div>`,
    className: "sf-cluster-wrap",
    iconSize: L.point(size, size),
    iconAnchor: L.point(size / 2, size / 2),
  });
}

function initMap() {
  map = L.map("map", {
    center: [37.77, -122.437],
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

  if (typeof L.markerClusterGroup === "function") {
    markersLayer = L.markerClusterGroup({
      showCoverageOnHover: false,
      maxClusterRadius: 42,
      spiderfyOnMaxZoom: true,
      disableClusteringAtZoom: 17,
      spiderfyDistanceMultiplier: 1.35,
      animate: !prefersReducedMotion(),
      iconCreateFunction: createClusterIcon,
    });
    markersLayer.on("animationend", syncActivePin);
    markersLayer.on("spiderfied", syncActivePin);
    markersLayer.on("unspiderfied", syncActivePin);
  } else {
    markersLayer = L.layerGroup();
  }
  markersLayer.addTo(map);

  map.on("moveend", () => {
    if (state.filterByMap && !suppressMapFilter) applyFilters(false);
  });
  map.on("zoomend", syncActivePin);

  const mapEl = document.getElementById("map");
  if (typeof ResizeObserver !== "undefined") {
    new ResizeObserver(() => {
      if (map) map.invalidateSize(false);
    }).observe(mapEl);
  }
}

function checkFeature(item, flag) {
  if (flag === "in_unit_laundry") return /in[\s\-]?unit/i.test(item.laundry || "");
  if (flag === "rent_control") {
    const s = String(item.rent_control || "").trim();
    if (!s) return false;
    if (/(?:exempt|costa[\s\-]?hawkins|\bno\b|\bnot\b|\bnone\b|post[\s\-]?1979|unlikely)/i.test(s)) {
      return false;
    }
    if (/^verify\b/i.test(s)) return false;
    return /(?:yes|pre[\s\-]?1979|likely|rent[\s\-]?controlled|rent ordinance)/i.test(s);
  }
  if (flag === "parking") {
    const s = String(item.parking || "").trim();
    if (!s) return false;
    if (/(?:no parking|\bnone\b|street(?: parking)? only|not available|unavailable)/i.test(s)) {
      return false;
    }
    return /(?:included|garage|carport|dedicated|available|assigned|off[\s\-]?street|spot)/i.test(s);
  }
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
  if (checkFeature(item, "in_unit_laundry")) parts.push("In-unit W/D");
  if (checkFeature(item, "parking")) parts.push("Parking avail");
  if (/walk-in|closet/i.test(blob)) parts.push("Big closets");
  if (/top floor|bright|sunlit|hardwood/i.test(blob)) parts.push("Bright, hardwood");
  if (parts.length < 2 && checkFeature(item, "rent_control")) parts.push("Rent controlled");
  if (parts.length === 0 && /on-site|shared|building/i.test(item.laundry || "")) parts.push("On-site laundry");
  return parts.slice(0, 2).join(" · ");
}

function populateFilterOptions() {
  const hoodCounts = new Map();
  const sourceCounts = new Map();

  state.listings.forEach((item) => {
    const hood = String(item.neighborhood || "").trim();
    if (hood) hoodCounts.set(hood, (hoodCounts.get(hood) || 0) + 1);

    getListingSources(item).forEach((src) => {
      sourceCounts.set(src, (sourceCounts.get(src) || 0) + 1);
    });
  });

  const sortedHoods = Array.from(hoodCounts.entries()).sort((a, b) =>
    b[1] !== a[1] ? b[1] - a[1] : a[0].localeCompare(b[0])
  );
  const sortedSources = Array.from(sourceCounts.entries()).sort((a, b) =>
    b[1] !== a[1] ? b[1] - a[1] : a[0].localeCompare(b[0])
  );

  const hoodSelect = document.getElementById("neighborhood-select");
  if (hoodSelect) {
    const prev = state.neighborhood;
    hoodSelect.innerHTML =
      `<option value="all">All neighborhoods</option>` +
      sortedHoods
        .map(([name, count]) => `<option value="${esc(name)}">${esc(name)} (${count})</option>`)
        .join("");
    if (prev !== "all" && hoodCounts.has(prev)) {
      hoodSelect.value = prev;
    } else {
      state.neighborhood = "all";
      hoodSelect.value = "all";
    }
  }

  const sourceSelect = document.getElementById("source-select");
  if (sourceSelect) {
    const prev = state.source;
    sourceSelect.innerHTML =
      `<option value="all">All sources</option>` +
      sortedSources
        .map(([name, count]) => `<option value="${esc(name)}">${esc(name)} (${count})</option>`)
        .join("");
    if (prev !== "all" && sourceCounts.has(prev)) {
      sourceSelect.value = prev;
    } else {
      state.source = "all";
      sourceSelect.value = "all";
    }
  }
}

function isFromLatestScan(item) {
  if (!item) return false;
  if (item.is_new_today) return true;
  if (item.status === "PRICE_DROP") return true;
  if (state.meta && state.meta.updated_date && item.first_seen === state.meta.updated_date) return true;
  return false;
}

function applyFilters(refitMap = false) {
  const q = state.search.trim().toLowerCase();
  const bounds = state.filterByMap && map ? map.getBounds() : null;
  const showHidden = state.flags.has("show_dismissed");

  const out = state.listings.filter((item) => {
    const id = item.id;
    if (state.hidden.has(id) && !showHidden) return false;
    if (state.savedOnly && !state.saved.has(id)) return false;
    if (state.newOnly && !state.savedOnly && !isFromLatestScan(item)) return false;

    if (item.price && Number(item.price) > state.maxPrice) return false;
    if (!matchesBeds(item, state.beds)) return false;

    if (state.tier === "Tier 1" && item.neighborhood_tier !== "Tier 1") return false;
    if (state.tier === "Tier 2" && !["Tier 1", "Tier 2"].includes(item.neighborhood_tier)) return false;

    if (state.neighborhood !== "all" && String(item.neighborhood || "").trim() !== state.neighborhood) {
      return false;
    }
    if (state.source !== "all" && !getListingSources(item).includes(state.source)) {
      return false;
    }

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
        ...getListingSources(item),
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
  const activeNewCount = state.listings.filter(
    (item) => !state.hidden.has(item.id) && isFromLatestScan(item)
  ).length;
  const newOnlyBtn = document.getElementById("new-only-btn");
  const newOnlyBadge = document.getElementById("new-only-count");
  if (newOnlyBtn) {
    newOnlyBtn.setAttribute("aria-pressed", String(state.newOnly && !state.savedOnly));
  }
  if (newOnlyBadge) {
    newOnlyBadge.textContent = activeNewCount ? `(${activeNewCount})` : "";
    newOnlyBadge.classList.toggle("hidden", activeNewCount === 0);
  }

  const savedCount = state.saved.size;
  const savedBadge = document.getElementById("starred-count");
  savedBadge.textContent = savedCount ? `(${savedCount})` : "";
  savedBadge.classList.toggle("hidden", savedCount === 0);

  document.getElementById("dismissed-count").textContent = String(state.hidden.size);
  document.getElementById("copy-starred-btn").classList.toggle("hidden", savedCount === 0);

  let extraFilters = state.flags.size;
  if (state.tier !== "all") extraFilters += 1;
  if (state.neighborhood !== "all") extraFilters += 1;
  if (state.source !== "all") extraFilters += 1;
  if (state.sort !== "score") extraFilters += 1;
  const fc = document.getElementById("filters-count");
  fc.textContent = extraFilters ? `(${extraFilters})` : "";
  fc.classList.toggle("hidden", extraFilters === 0);
  document.getElementById("filters-btn").classList.toggle("has-active", extraFilters > 0);

  const totalVisible = state.listings.filter((item) => !state.hidden.has(item.id)).length;
  const updated = state.meta.updated_date ? ` · Updated ${state.meta.updated_date}` : "";
  if (state.newOnly && !state.savedOnly) {
    document.getElementById("result-summary").textContent =
      `${state.filtered.length} new from last scan (${totalVisible} total)${updated}`;
  } else {
    document.getElementById("result-summary").textContent =
      `${state.filtered.length} apartment${state.filtered.length === 1 ? "" : "s"}${updated}`;
  }
}

function renderCards() {
  const grid = document.getElementById("cards-grid");
  const empty = document.getElementById("empty-state");
  activeCardEl = null;

  if (!state.filtered.length) {
    grid.innerHTML = "";
    const emptyTitle = empty.querySelector(".empty-title");
    const emptyBtn = document.getElementById("empty-reset-btn");
    if (emptyTitle && emptyBtn) {
      if (state.newOnly && !state.savedOnly && state.listings.length > 0) {
        emptyTitle.textContent = "No new apartments match from the last scan.";
        emptyBtn.textContent = `Show all ${state.listings.length} apartments`;
      } else {
        emptyTitle.textContent = "No apartments match these filters.";
        emptyBtn.textContent = "Reset filters";
      }
    }
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");

  const htmlParts = new Array(state.filtered.length);
  for (let idx = 0; idx < state.filtered.length; idx += 1) {
    const item = state.filtered[idx];
    const id = item.id;
    const photos = getPhotos(item);
    const preferredIdx = photos.length ? (state.photoIdx.get(id) || 0) % photos.length : 0;
    const curIdx = findNextWorkingPhotoIdx(item, preferredIdx, 1);
    if (curIdx >= 0) state.photoIdx.set(id, curIdx);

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

    const loadingAttr = idx < 8 ? 'loading="eager"' : 'loading="lazy"';
    const priorityAttr = idx < 4 ? ' fetchpriority="high"' : "";
    const photoHtml =
      curIdx >= 0
        ? `<img src="${esc(photos[curIdx])}" alt="${esc(shortAddress(item.address))}" ${loadingAttr}${priorityAttr} decoding="async" referrerpolicy="no-referrer" data-card-img="1" data-img-id="${esc(id)}" data-img-idx="${curIdx}" />
           <div class="photo-empty hidden">Photo unavailable</div>`
        : `<div class="photo-empty">${photos.length ? "Photo unavailable" : "No photos"}</div>`;

    const failed = state.failedPhotos.get(id);
    const workingCount = photos.length - (failed ? failed.size : 0);
    const dotsCount = Math.min(Math.max(workingCount, 0), 5);
    const dotsHtml =
      curIdx >= 0 && workingCount > 1
        ? `<button type="button" class="photo-arrow photo-prev" data-action="prev" data-id="${esc(id)}" aria-label="Previous photo">&#8249;</button>
           <button type="button" class="photo-arrow photo-next" data-action="next" data-id="${esc(id)}" aria-label="Next photo">&#8250;</button>
           <div class="photo-dots">${Array.from({ length: dotsCount }, (_, i) => `<span class="photo-dot ${i === (curIdx % dotsCount) ? "active" : ""}"></span>`).join("")}</div>`
        : "";

    const note = conciseCardNote(item);

    htmlParts[idx] = `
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
  }

  grid.innerHTML = htmlParts.join("");
  if (state.activeId) {
    activeCardEl = grid.querySelector(`.card[data-id="${CSS.escape(state.activeId)}"]`);
  }
}

function renderMarkers(refit = false) {
  if (!map || !markersLayer) return;
  markersLayer.clearLayers();
  markersById.clear();
  activeClusterEl = null;

  const coords = [];
  const used = new Map();
  const batch = [];

  state.filtered.forEach((item) => {
    if (!item.lat || !item.lng) return;
    let lat = Number(item.lat);
    let lng = Number(item.lng);
    if (!Number.isFinite(lat) || !Number.isFinite(lng)) return;

    // Slightly separate identical coordinates so stacked units stay clickable at max zoom
    const cell = `${lat.toFixed(4)},${lng.toFixed(4)}`;
    const count = used.get(cell) || 0;
    if (count > 0) {
      const angle = count * 1.4;
      lat += Math.cos(angle) * 0.00018;
      lng += Math.sin(angle) * 0.00018;
    }
    used.set(cell, count + 1);
    coords.push([lat, lng]);

    const isTier1 = item.neighborhood_tier === "Tier 1";
    const isSaved = state.saved.has(item.id);
    const tierCls = isTier1 ? "tier-1" : "tier-2";
    const savedCls = isSaved ? "is-saved" : "";
    const activeCls = state.activeId === item.id ? "is-active" : "";

    const icon = L.divIcon({
      className: "sf-pin-wrap",
      html: `<div class="sf-pin ${tierCls} ${savedCls} ${activeCls}">${fmtPinPrice(item.price)}</div>`,
      iconSize: [64, 26],
      iconAnchor: [32, 13],
    });

    const marker = L.marker([lat, lng], {
      icon,
      zIndexOffset: state.activeId === item.id ? 1000 : isTier1 ? 200 : 50,
      _isTier1: isTier1,
      _isSaved: isSaved,
    });

    const photos = getPhotos(item);
    const firstPhotoIdx = findNextWorkingPhotoIdx(item, state.photoIdx.get(item.id) || 0, 1);
    const img = firstPhotoIdx >= 0 ? photos[firstPhotoIdx] : "";
    const link = item.urls && item.urls[0] ? item.urls[0] : null;
    const popupHtml = `
      <div class="popup-box" data-open-drawer="${esc(item.id)}">
        ${img ? `<img src="${esc(img)}" referrerpolicy="no-referrer" decoding="async" alt="" data-popup-img="1" data-img-id="${esc(item.id)}" data-img-idx="${firstPhotoIdx}" />` : ""}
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

    marker.bindPopup(popupHtml, {
      closeButton: true,
      maxWidth: 250,
      autoPanPaddingTopLeft: [56, 68],
      autoPanPaddingBottomRight: [20, 20],
    });

    // Never call setIcon() inside click handler - toggle class in place so popup stays open
    marker.on("click", () => {
      highlightListing(item.id, true);
    });

    batch.push(marker);
    markersById.set(item.id, { marker, item });
  });

  if (typeof markersLayer.addLayers === "function") {
    markersLayer.addLayers(batch);
  } else {
    batch.forEach((m) => m.addTo(markersLayer));
  }

  if (refit && coords.length > 0 && !state.filterByMap) {
    map.fitBounds(coords, { padding: [36, 36], maxZoom: 15 });
  }
  syncActivePin();
}

function syncActivePin() {
  if (activeClusterEl) {
    activeClusterEl.classList.remove("is-active");
    activeClusterEl = null;
  }
  if (!state.activeId || !markersById.has(state.activeId)) return;

  const entry = markersById.get(state.activeId);
  const pinEl = entry.marker.getElement()?.querySelector(".sf-pin");
  if (pinEl) {
    pinEl.classList.add("is-active");
    entry.marker.setZIndexOffset(1000);
    return;
  }

  if (markersLayer && typeof markersLayer.getVisibleParent === "function") {
    const parent = markersLayer.getVisibleParent(entry.marker);
    if (parent && parent !== entry.marker) {
      const clusterEl = parent.getElement()?.querySelector(".sf-cluster");
      if (clusterEl) {
        clusterEl.classList.add("is-active");
        activeClusterEl = clusterEl;
      }
    }
  }
}

function highlightListing(id, scrollCard = false) {
  if (state.activeId && state.activeId !== id && markersById.has(state.activeId)) {
    const prevEntry = markersById.get(state.activeId);
    const prevPin = prevEntry.marker.getElement()?.querySelector(".sf-pin");
    if (prevPin) prevPin.classList.remove("is-active");
    prevEntry.marker.setZIndexOffset(prevEntry.item.neighborhood_tier === "Tier 1" ? 200 : 50);
  }
  state.activeId = id;
  syncActivePin();

  if (activeCardEl && activeCardEl.dataset.id !== id) {
    activeCardEl.classList.remove("is-selected");
    activeCardEl = null;
  }
  if (id) {
    const card = activeCardEl || document.querySelector(`.card[data-id="${CSS.escape(id)}"]`);
    if (card) {
      card.classList.add("is-selected");
      activeCardEl = card;
      if (scrollCard) {
        const img = card.querySelector("img[loading='lazy']");
        if (img) img.loading = "eager";
        card.scrollIntoView({
          behavior: prefersReducedMotion() ? "auto" : "smooth",
          block: "center",
        });
      }
    }
  }
}

function runWithSuppressedMapFilter(fn) {
  suppressMapFilter = true;
  clearTimeout(suppressMapTimer);
  try {
    fn();
  } finally {
    suppressMapTimer = setTimeout(() => {
      suppressMapFilter = false;
    }, 600);
  }
}

function focusMarker(id) {
  const entry = markersById.get(id);
  if (!entry || !map || state.view === "list") return;

  const animate = !prefersReducedMotion();

  if (markersLayer && typeof markersLayer.getVisibleParent === "function" && typeof markersLayer.zoomToShowLayer === "function") {
    const parent = markersLayer.getVisibleParent(entry.marker);
    if (parent && parent !== entry.marker) {
      runWithSuppressedMapFilter(() => {
        markersLayer.zoomToShowLayer(entry.marker, () => {
          syncActivePin();
        });
      });
      return;
    }
  }

  runWithSuppressedMapFilter(() => {
    map.panTo(entry.marker.getLatLng(), { animate });
  });
  syncActivePin();
}

function handleBrokenImage(img) {
  const id = img.dataset.imgId;
  const item = state.listingById.get(id);
  if (!item) return;

  const photos = getPhotos(item);
  const failedIdx = Number(img.dataset.imgIdx);
  if (!img._triedIdx) img._triedIdx = new Set();

  if (Number.isInteger(failedIdx) && failedIdx >= 0) {
    img._triedIdx.add(failedIdx);
    getFailedSet(id).add(failedIdx);
  }

  // Thumbnail in drawer: just hide broken thumbnail
  if (img.classList.contains("gallery-thumb")) {
    img.classList.add("hidden");
    return;
  }

  const nextIdx = findNextWorkingPhotoIdx(item, (Number.isInteger(failedIdx) ? failedIdx : 0) + 1, 1, img._triedIdx);

  if (img.dataset.cardImg) {
    const card = img.closest(".card");
    if (nextIdx >= 0) {
      state.photoIdx.set(id, nextIdx);
      img.dataset.imgIdx = String(nextIdx);
      img.src = photos[nextIdx];
      if (card) {
        const dots = card.querySelectorAll(".photo-dot");
        if (dots.length) {
          const activeDot = nextIdx % dots.length;
          dots.forEach((d, i) => d.classList.toggle("active", i === activeDot));
        }
      }
    } else {
      img.style.display = "none";
      if (card) {
        const fb = card.querySelector(".photo-empty");
        if (fb) fb.classList.remove("hidden");
        card.querySelectorAll(".photo-arrow, .photo-dots").forEach((el) => el.classList.add("hidden"));
      }
    }
    return;
  }

  if (img.dataset.popupImg) {
    if (nextIdx >= 0) {
      img.dataset.imgIdx = String(nextIdx);
      img.src = photos[nextIdx];
    } else {
      img.style.display = "none";
    }
    return;
  }

  if (img.id === "drawer-main-img") {
    if (nextIdx >= 0) {
      state.drawerPhotoIdx = nextIdx;
      state.photoIdx.set(id, nextIdx);
      img.dataset.imgIdx = String(nextIdx);
      img.src = photos[nextIdx];
      const failed = state.failedPhotos.get(id);
      const workingIndices = photos.map((_, i) => i).filter((i) => !failed || !failed.has(i));
      const pos = Math.max(0, workingIndices.indexOf(nextIdx));
      const countEl = document.querySelector("#drawer-body .gallery-count");
      if (countEl) countEl.textContent = `${pos + 1} / ${workingIndices.length}`;
      document.querySelectorAll("#drawer-body .gallery-thumb").forEach((t) => {
        const ti = Number(t.dataset.thumb);
        if (failed && failed.has(ti)) t.classList.add("hidden");
        t.classList.toggle("active", ti === nextIdx);
      });
    } else {
      img.style.display = "none";
      const wrap = img.closest(".gallery-main");
      if (wrap) {
        const fb = wrap.querySelector(".photo-empty");
        if (fb) fb.classList.remove("hidden");
        wrap.querySelectorAll(".photo-arrow, .gallery-count").forEach((el) => el.classList.add("hidden"));
      }
    }
  }
}

function stepCardPhoto(id, delta) {
  const item = state.listingById.get(id);
  const photos = getPhotos(item);
  if (!item || photos.length <= 1) return;

  const cur = state.photoIdx.get(id) || 0;
  const step = delta >= 0 ? 1 : -1;
  const next = findNextWorkingPhotoIdx(item, cur + step, step);
  if (next < 0) return;
  state.photoIdx.set(id, next);

  const card = document.querySelector(`.card[data-id="${CSS.escape(id)}"]`);
  if (!card) return;
  const img = card.querySelector(".photo-frame img");
  if (img) {
    img.style.display = "block";
    img.dataset.imgIdx = String(next);
    img.src = photos[next];
    const fb = card.querySelector(".photo-empty");
    if (fb) fb.classList.add("hidden");
  }
  const dots = card.querySelectorAll(".photo-dot");
  if (dots.length) {
    const activeDot = next % dots.length;
    dots.forEach((d, i) => d.classList.toggle("active", i === activeDot));
  }
}

function updateDrawerPhoto(nextIdx) {
  const item = state.listingById.get(state.drawerId);
  const photos = getPhotos(item);
  if (!item || !photos.length || nextIdx < 0 || nextIdx >= photos.length) return;

  state.drawerPhotoIdx = nextIdx;
  const img = document.getElementById("drawer-main-img");
  if (!img) {
    renderDrawer();
    return;
  }

  img.style.display = "block";
  img.dataset.imgIdx = String(nextIdx);
  img.src = photos[nextIdx];
  const wrap = img.closest(".gallery-main");
  if (wrap) {
    const fb = wrap.querySelector(".photo-empty");
    if (fb) fb.classList.add("hidden");
  }

  const failed = state.failedPhotos.get(item.id);
  const workingIndices = photos.map((_, i) => i).filter((i) => !failed || !failed.has(i));
  const pos = Math.max(0, workingIndices.indexOf(nextIdx));
  const countEl = document.querySelector("#drawer-body .gallery-count");
  if (countEl) countEl.textContent = `${pos + 1} / ${workingIndices.length}`;

  let activeThumb = null;
  document.querySelectorAll("#drawer-body .gallery-thumb").forEach((t) => {
    const isMatch = Number(t.dataset.thumb) === nextIdx;
    t.classList.toggle("active", isMatch);
    if (isMatch) activeThumb = t;
  });
  if (activeThumb) {
    activeThumb.scrollIntoView({
      inline: "nearest",
      block: "nearest",
      behavior: prefersReducedMotion() ? "auto" : "smooth",
    });
  }
}

function stepDrawerPhoto(delta) {
  const item = state.listingById.get(state.drawerId);
  const photos = getPhotos(item);
  if (!item || photos.length <= 1) return;
  const step = delta >= 0 ? 1 : -1;
  const next = findNextWorkingPhotoIdx(item, state.drawerPhotoIdx + step, step);
  if (next >= 0) {
    updateDrawerPhoto(next);
  }
}

function openDrawer(id) {
  const item = state.listingById.get(id);
  if (!item) return;
  state.drawerId = id;
  const preferred = state.photoIdx.get(id) || 0;
  const safeIdx = findNextWorkingPhotoIdx(item, preferred, 1);
  state.drawerPhotoIdx = safeIdx >= 0 ? safeIdx : 0;
  highlightListing(id, false);
  renderDrawer();
  document.getElementById("drawer-backdrop").classList.remove("hidden");
  document.getElementById("detail-drawer").classList.remove("hidden");
  focusMarker(id);
}

function renderDrawer() {
  const item = state.listingById.get(state.drawerId);
  if (!item) return;

  const isSaved = state.saved.has(item.id);
  const isHidden = state.hidden.has(item.id);
  const starBtn = document.getElementById("drawer-star");
  starBtn.textContent = isSaved ? "Saved" : "Save";
  starBtn.setAttribute("aria-pressed", String(isSaved));
  document.getElementById("drawer-hide").textContent = isHidden ? "Restore" : "Hide";

  const photos = getPhotos(item);
  const failed = state.failedPhotos.get(item.id);
  const idx = findNextWorkingPhotoIdx(item, state.drawerPhotoIdx, 1);
  if (idx >= 0) state.drawerPhotoIdx = idx;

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

  const workingIndices = photos.map((_, i) => i).filter((i) => !failed || !failed.has(i));
  const workingCount = workingIndices.length;
  const workingPos = Math.max(0, workingIndices.indexOf(idx));
  const galleryHtml =
    idx >= 0
      ? `<div class="gallery-main">
           <img id="drawer-main-img" src="${esc(photos[idx])}" alt="${esc(shortAddress(item.address))}" referrerpolicy="no-referrer" decoding="async" data-img-id="${esc(item.id)}" data-img-idx="${idx}" />
           <div class="photo-empty hidden">Photo unavailable</div>
           ${workingCount > 1 ? `<button type="button" class="photo-arrow photo-prev" id="d-prev" aria-label="Previous photo">&#8249;</button><button type="button" class="photo-arrow photo-next" id="d-next" aria-label="Next photo">&#8250;</button>` : ""}
           <span class="gallery-count">${workingPos + 1} / ${workingCount}</span>
         </div>
         ${
           workingCount > 1
             ? `<div class="gallery-strip">${photos
                 .map((p, i) =>
                   failed && failed.has(i)
                     ? ""
                     : `<img class="gallery-thumb ${i === idx ? "active" : ""}" src="${esc(p)}" data-thumb="${i}" data-img-id="${esc(item.id)}" data-img-idx="${i}" loading="lazy" decoding="async" referrerpolicy="no-referrer" alt="" />`
                 )
                 .join("")}</div>`
             : ""
         }`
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

function closeFiltersPopover() {
  const popover = document.getElementById("filters-popover");
  const filtersBtn = document.getElementById("filters-btn");
  if (popover && !popover.classList.contains("hidden")) {
    popover.classList.add("hidden");
    if (filtersBtn) filtersBtn.setAttribute("aria-expanded", "false");
    return true;
  }
  return false;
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
  state.neighborhood = "all";
  state.source = "all";
  state.sort = "score";
  state.newOnly = false;
  state.savedOnly = false;
  state.flags.clear();
  state.filterByMap = false;

  document.getElementById("search-input").value = "";
  document.getElementById("price-select").value = "5500";
  document.getElementById("tier-select").value = "all";
  document.getElementById("neighborhood-select").value = "all";
  document.getElementById("source-select").value = "all";
  document.getElementById("sort-select").value = "score";
  document.getElementById("map-bounds-checkbox").checked = false;
  document.getElementById("new-only-btn").setAttribute("aria-pressed", "false");
  document.getElementById("starred-btn").setAttribute("aria-pressed", "false");
  document.querySelectorAll("#beds-filter .seg-item").forEach((b) => b.classList.toggle("active", b.dataset.beds === "all"));
  document.querySelectorAll('#filters-popover input[type="checkbox"]').forEach((c) => { c.checked = false; });

  applyFilters(true);
}

function bindEvents() {
  document.getElementById("search-input").addEventListener("input", (e) => {
    state.search = e.target.value;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => applyFilters(false), 80);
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
  document.getElementById("close-filters-btn").addEventListener("click", closeFiltersPopover);
  document.addEventListener("click", (e) => {
    if (!popover.classList.contains("hidden") && !popover.contains(e.target) && e.target !== filtersBtn) {
      closeFiltersPopover();
    }
  });

  document.getElementById("tier-select").addEventListener("change", (e) => {
    state.tier = e.target.value;
    applyFilters(false);
  });
  document.getElementById("neighborhood-select").addEventListener("change", (e) => {
    state.neighborhood = e.target.value;
    applyFilters(false);
  });
  document.getElementById("source-select").addEventListener("change", (e) => {
    state.source = e.target.value;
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

  document.getElementById("new-only-btn").addEventListener("click", () => {
    state.savedOnly = false;
    document.getElementById("starred-btn").setAttribute("aria-pressed", "false");
    state.newOnly = !state.newOnly;
    document.getElementById("new-only-btn").setAttribute("aria-pressed", String(state.newOnly));
    applyFilters(true);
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

  // Broken image auto-advance (capture phase since img error does not bubble)
  const onImgError = (e) => {
    const target = e.target;
    if (target && target.tagName === "IMG" && target.dataset.imgId) {
      handleBrokenImage(target);
    }
  };
  const grid = document.getElementById("cards-grid");
  const drawerBody = document.getElementById("drawer-body");
  const mapEl = document.getElementById("map");
  grid.addEventListener("error", onImgError, true);
  drawerBody.addEventListener("error", onImgError, true);
  mapEl.addEventListener("error", onImgError, true);

  // Card clicks & hover sync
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

  grid.addEventListener("pointermove", (e) => {
    if (e.clientX === lastHoverX && e.clientY === lastHoverY) return;
    lastHoverX = e.clientX;
    lastHoverY = e.clientY;
    const card = e.target.closest(".card[data-id]");
    if (card && card.dataset.id !== state.activeId) {
      highlightListing(card.dataset.id, false);
    }
  });

  // Map popup -> open drawer
  mapEl.addEventListener("click", (e) => {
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
  drawerBody.addEventListener("click", (e) => {
    if (e.target.id === "d-prev") {
      stepDrawerPhoto(-1);
    } else if (e.target.id === "d-next") {
      stepDrawerPhoto(1);
    } else if (e.target.dataset.thumb !== undefined) {
      updateDrawerPhoto(Number(e.target.dataset.thumb));
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (state.drawerId) closeDrawer();
      closeFiltersPopover();
      return;
    }
    if (!state.drawerId) return;
    if (e.key === "ArrowLeft") {
      stepDrawerPhoto(-1);
    } else if (e.key === "ArrowRight") {
      stepDrawerPhoto(1);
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
    state.listingById.clear();
    state.listings = (payload.listings || []).map((item, i) => {
      const normalized = {
        ...item,
        id: item.dedup_key || item.id || `listing_${i}`,
      };
      state.listingById.set(normalized.id, normalized);
      return normalized;
    });
    populateFilterOptions();
    applyFilters(true);
  } catch (err) {
    document.getElementById("result-summary").textContent = "Could not load listings";
    document.getElementById("cards-grid").innerHTML =
      `<div class="empty-state"><p class="empty-title">${esc(err.message)}</p></div>`;
  }
}

boot();
