/* SF Housing - Photo-first aggregator with clustered Leaflet map */

const STORAGE_SAVED = "sf_housing_starred_v1";
const STORAGE_HIDDEN = "sf_housing_dismissed_v1";
const STORAGE_COMMENTS = "sf_housing_comments_v1";
const STORAGE_VIEWED = "sf_housing_viewed_v1";
const STORAGE_VIEWED_URLS = "sf_housing_viewed_urls_v1";
const STORAGE_VIEWED_PRICES = "sf_housing_viewed_prices_v1";
const STORAGE_SEEN_BASELINE = "sf_housing_seen_baseline_v1";
const STORAGE_PENDING_OPS = "sf_housing_pending_ops_v1";
const STORAGE_SHARED_BUCKET = "sf_housing_shared_bucket";
const STORAGE_SHARED_UPDATED_AT = "sf_housing_shared_updated_at_v1";
const DEFAULT_SHARED_BUCKET = "sfh_shared_35326e6c765ce93bc828a66a";
const MAX_COMMENT_LEN = 1000;
const DEFAULT_FOCUS_ZOOM = 14;

function resolveSharedStateUrl() {
  let bucket = DEFAULT_SHARED_BUCKET;
  try {
    const hash = typeof window !== "undefined" ? String(window.location.hash || "") : "";
    const m = hash.match(/(?:^|[#&])bucket=([a-zA-Z0-9_-]{8,128})/);
    if (m) {
      localStorage.setItem(STORAGE_SHARED_BUCKET, m[1]);
      bucket = m[1];
    } else {
      const stored = localStorage.getItem(STORAGE_SHARED_BUCKET);
      if (stored && /^[a-zA-Z0-9_-]{8,128}$/.test(stored)) {
        bucket = stored;
      }
    }
  } catch {}
  return `https://textdb.dev/api/data/${bucket}`;
}

const SHARED_STATE_URL = resolveSharedStateUrl();
const MOBILE_BREAKPOINT_PX = 860;

function isMobileViewport() {
  return typeof window !== "undefined" && window.innerWidth <= MOBILE_BREAKPOINT_PX;
}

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
  view: isMobileViewport() ? "list" : "split",
  newOnly: false,
  unseenOnly: false,
  savedOnly: false,
  flags: new Set(),
  filterByMap: false,
  lastValidMapBounds: null,
  evictedDelistedIds: new Set(),
  saved: new Set(loadJson(STORAGE_SAVED, []).filter((x) => typeof x === "string" && x.trim()).map((x) => x.trim())),
  hidden: new Set(loadJson(STORAGE_HIDDEN, []).filter((x) => typeof x === "string" && x.trim()).map((x) => x.trim())),
  comments: loadComments(),
  viewed: new Set(loadJson(STORAGE_VIEWED, []).filter((x) => typeof x === "string" && x.trim()).map((x) => x.trim())),
  viewedUrls: new Set(loadJson(STORAGE_VIEWED_URLS, []).filter((x) => typeof x === "string" && x.trim()).map((x) => x.trim())),
  viewedPrices: loadViewedPrices(),
  sessionScrollSeenIds: new Set(),
  uniqueUrlKeysById: new Map(),
  groups: [],
  groupsByKey: new Map(),
  groupKeyByItemId: new Map(),
  expandedGroups: new Set(),
  collapsedGroups: new Set(),
  photoIdx: new Map(),
  failedPhotos: new Map(),
  activeId: null,
  drawerId: null,
  drawerLastIdx: -1,
  drawerPhotoIdx: 0,
  lightboxOpen: false,
};

let map = null;
let markersLayer = null;
let beaconLayer = null;
let beaconMarker = null;
const markersById = new Map();
let activeClusterEl = null;
let activeCardEl = null;
let lastDrawerFocusEl = null;
let lastLightboxFocusEl = null;
let suppressMapFilter = false;
let suppressMapFilterMode = "timer";
let suppressMapTimer = null;
let lastHoverX = -1;
let lastHoverY = -1;
let searchTimer = null;
let noteSaveTimer = null;
let noteSaveTargetId = null;
let noteStatusTimer = null;
let sharedWriteQueue = Promise.resolve();
let sharedPendingOpsCount = 0;
let pullInFlight = false;
let localUpdatedAt = loadUpdatedAt();
let pendingSyncOps = loadJson(STORAGE_PENDING_OPS, []);
if (!Array.isArray(pendingSyncOps)) pendingSyncOps = [];
const inFlightSyncOps = new Set();
let savedFeedScrollTop = 0;
let pendingMapRefit = false;
let scrollSeenObserver = null;
const scrollSeenVisibleIds = new Set();
let scrollSeenLastTop = 0;
let lastScrollDownAt = 0;
let scrollSeenSuppressed = false;
let scrollSeenSuppressTimer = null;
let scrollSeenRaf = 0;

function getItemKeys(item) {
  if (!item) return [];
  const keys = [];
  const seen = new Set();
  const push = (k) => {
    if (typeof k === "string" && k && !seen.has(k)) {
      seen.add(k);
      keys.push(k);
    }
  };
  push(item.id);
  if (item.dedup_key && item.dedup_key !== item.id) push(item.dedup_key);
  if (Array.isArray(item.legacy_ids)) item.legacy_ids.forEach(push);
  return keys;
}

function hasItemInSet(setObj, item) {
  if (!item || !setObj) return false;
  if (setObj.has(item.id)) return true;
  if (item.dedup_key && setObj.has(item.dedup_key)) return true;
  if (Array.isArray(item.legacy_ids)) {
    for (const lid of item.legacy_ids) {
      if (typeof lid === "string" && setObj.has(lid)) return true;
    }
  }
  return false;
}

function isSaved(item) {
  return hasItemInSet(state.saved, item);
}

function isHidden(item) {
  return hasItemInSet(state.hidden, item);
}

function normalizeCommentText(raw) {
  return String(raw ?? "")
    .replace(/\r\n?/g, "\n")
    .trim()
    .slice(0, MAX_COMMENT_LEN);
}

function normalizeCommentMap(raw) {
  const out = {};
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return out;
  for (const [rawKey, rawVal] of Object.entries(raw)) {
    const key = typeof rawKey === "string" ? rawKey.trim() : "";
    if (!key) continue;
    let text = "";
    let updatedAt = 0;
    if (typeof rawVal === "string") {
      text = normalizeCommentText(rawVal);
    } else if (rawVal && typeof rawVal === "object" && !Array.isArray(rawVal)) {
      text = normalizeCommentText(rawVal.text);
      const num = Number(rawVal.updated_at);
      if (Number.isFinite(num) && num > 0) updatedAt = Math.round(num);
    }
    if (!text) continue;
    out[key] = { text, updated_at: updatedAt };
  }
  return out;
}

function loadComments() {
  return normalizeCommentMap(loadJson(STORAGE_COMMENTS, {}));
}

function saveComments() {
  safeLocalStorageSet(STORAGE_COMMENTS, JSON.stringify(state.comments));
}

function cloneComments(mapObj) {
  const out = {};
  if (!mapObj || typeof mapObj !== "object") return out;
  for (const [k, v] of Object.entries(mapObj)) {
    if (!v || typeof v.text !== "string" || !v.text) continue;
    out[k] = { text: v.text, updated_at: Number(v.updated_at) || 0 };
  }
  return out;
}

function commentsEqual(a, b) {
  const keysA = Object.keys(a || {});
  const keysB = Object.keys(b || {});
  if (keysA.length !== keysB.length) return false;
  for (const k of keysA) {
    const va = a[k];
    const vb = b[k];
    if (!va || !vb) return false;
    if (va.text !== vb.text || (Number(va.updated_at) || 0) !== (Number(vb.updated_at) || 0)) {
      return false;
    }
  }
  return true;
}

function hasAnyComments(mapObj) {
  return Boolean(mapObj && Object.keys(mapObj).length > 0);
}

function getCommentEntry(itemOrId) {
  if (!itemOrId || !state.comments) return null;
  const item = typeof itemOrId === "string" ? state.listingById.get(itemOrId) : itemOrId;
  const keys = item ? getItemKeys(item) : typeof itemOrId === "string" ? [itemOrId] : [];
  let best = null;
  for (const k of keys) {
    const entry = state.comments[k];
    if (!entry || !entry.text) continue;
    if (!best || (Number(entry.updated_at) || 0) > (Number(best.updated_at) || 0)) {
      best = entry;
    }
  }
  return best;
}

function getCommentText(itemOrId) {
  const entry = getCommentEntry(itemOrId);
  return entry ? entry.text : "";
}

function hasComment(itemOrId) {
  return Boolean(getCommentText(itemOrId));
}

function isPriceDrop(item) {
  if (!item) return false;
  if (String(item.status || "").toUpperCase() === "PRICE_DROP") return true;
  const dropAmt = Number(item.price_drop_amount);
  return Number.isFinite(dropAmt) && dropAmt > 0;
}

function loadViewedPrices() {
  const raw = loadJson(STORAGE_VIEWED_PRICES, {});
  const out = {};
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return out;
  for (const [k, v] of Object.entries(raw)) {
    const num = Number(v);
    if (typeof k === "string" && k.trim() && Number.isFinite(num) && num > 0) {
      out[k.trim()] = num;
    }
  }
  return out;
}

function normalizeTrackingUrl(rawUrl) {
  const s = String(rawUrl || "").trim();
  if (!s || !/^https?:\/\//i.test(s)) return "";
  try {
    const u = new URL(s);
    const host = u.hostname.toLowerCase().replace(/^www\./, "");
    const path = u.pathname.replace(/\/+$/, "");
    if (!host || !path || path === "/") return "";
    const unitParams = [];
    for (const key of ["unit", "apt", "suite"]) {
      const val = (u.searchParams.get(key) || "").trim();
      if (val) unitParams.push(`${key}=${encodeURIComponent(val.toLowerCase())}`);
    }
    const hashRaw = (u.hash || "").trim();
    const unitHash = /^#unit[-_a-z0-9]+$/i.test(hashRaw) ? hashRaw.toLowerCase() : "";
    const qs = unitParams.length ? `?${unitParams.join("&")}` : "";
    const norm = `${host}${path}${qs}${unitHash}`;
    return `url:${norm}`;
  } catch {
    return "";
  }
}

function isBuildingContainerUrl(normUrlKey, item = null) {
  const low = String(normUrlKey || "").toLowerCase();
  if (!low.startsWith("url:")) return true;
  if (
    low.includes("?unit=") ||
    low.includes("&unit=") ||
    low.includes("?apt=") ||
    low.includes("&apt=") ||
    low.includes("?suite=") ||
    low.includes("&suite=") ||
    /#unit[-_a-z0-9]+/.test(low)
  ) {
    return false;
  }
  const body = low.slice(4);
  const itemHasUnit = Boolean(
    item &&
      (
        /#\s*[a-z0-9]/i.test(String(item.id || "")) ||
        /#\s*[a-z0-9]/i.test(String(item.dedup_key || "")) ||
        /#\s*[a-z0-9]/i.test(String(item.address || ""))
      )
  );
  if (
    body.includes("/apartment-buildings/") ||
    body.includes("/building/") ||
    body.includes("/buildings/") ||
    body.includes("sightmap.com/embed/") ||
    body.includes("rentable.co/") ||
    body.includes("apartmentlist.com/") ||
    body.includes("avaloncommunities.com/") ||
    body.includes("equityapartments.com/") ||
    body.includes("essexapartmenthomes.com/") ||
    body.includes("udr.com/") ||
    /(?:^|\/)(?:zillow\.com\/apartments\/|apartments\.com\/|rent\.com\/apartment\/|greystar\.com\/.+\/p_\d+)/.test(body) ||
    /(?:^|\/)hotpads\.com\/.+\/pad(?:$|[/?#])/.test(body) ||
    /(?:^|\/)realtor\.com\/rentals\/apartments\//.test(body) ||
    (/(?:^|\/)realtor\.com\/rentals\/details\//.test(body) && !/[-_](?:apt|unit|ste|suite)[-_a-z0-9]+/i.test(body)) ||
    (/(?:^|\/)redfin\.com\/.+\/apartment\//.test(body) && !/\/unit[-_a-z0-9]+\/apartment\//.test(body)) ||
    (itemHasUnit && /(?:^|\/)redfin\.com\/.+\/home\/\d+(?:$|[/?#])/.test(body) && !/\/(?:unit|apt)[-_a-z0-9]+\/home\//.test(body))
  ) {
    return true;
  }
  const segs = body.split("/").filter(Boolean);
  return segs.length < 2;
}

function rebuildUniqueUrlKeysIndex() {
  state.uniqueUrlKeysById.clear();
  const perItem = new Map();
  const counts = new Map();
  for (const item of state.listings) {
    const keys = new Set();
    const rawUrls = [];
    if (Array.isArray(item.urls)) {
      for (const u of item.urls) {
        rawUrls.push(typeof u === "string" ? u : u && u.url);
      }
    }
    if (item.url) rawUrls.push(item.url);
    for (const raw of rawUrls) {
      const uk = normalizeTrackingUrl(raw);
      if (uk && !isBuildingContainerUrl(uk, item)) keys.add(uk);
    }
    perItem.set(item.id, keys);
    for (const uk of keys) {
      counts.set(uk, (counts.get(uk) || 0) + 1);
    }
  }
  for (const [id, keys] of perItem.entries()) {
    const unique = [];
    for (const uk of keys) {
      if (counts.get(uk) === 1) unique.push(uk);
    }
    if (unique.length) state.uniqueUrlKeysById.set(id, unique);
  }
}

function getUniqueUrlKeys(item) {
  if (!item || !item.id) return [];
  return state.uniqueUrlKeysById.get(item.id) || [];
}

function getViewedPriceKeys(item) {
  if (!item) return [];
  const keys = getItemKeys(item);
  const seen = new Set(keys);
  for (const uk of getUniqueUrlKeys(item)) {
    if (!seen.has(uk)) {
      seen.add(uk);
      keys.push(uk);
    }
  }
  return keys;
}

function hasViewedItem(item) {
  if (!item) return false;
  if (hasItemInSet(state.viewed, item)) return true;
  const uks = getUniqueUrlKeys(item);
  for (const uk of uks) {
    if (state.viewedUrls.has(uk) || state.viewed.has(uk)) return true;
  }
  return false;
}

function getViewedPrice(item) {
  if (!item || !state.viewedPrices) return null;
  for (const k of getViewedPriceKeys(item)) {
    const val = state.viewedPrices[k];
    if (Number.isFinite(val) && val > 0) return val;
  }
  return null;
}

function saveViewedPrices() {
  safeLocalStorageSet(STORAGE_VIEWED_PRICES, JSON.stringify(state.viewedPrices));
}

function recordViewedPrice(item) {
  if (!item) return false;
  const price = Number(item.price);
  if (!Number.isFinite(price) || price <= 0) return false;
  let changed = false;
  for (const k of getViewedPriceKeys(item)) {
    if (state.viewedPrices[k] !== price) {
      state.viewedPrices[k] = price;
      changed = true;
    }
  }
  if (changed) saveViewedPrices();
  return changed;
}

function reconcileViewedAliases() {
  let viewedChanged = false;
  let urlsChanged = false;
  let pricesChanged = false;
  for (const item of state.listings) {
    if (!hasViewedItem(item)) continue;
    if (!state.viewed.has(item.id)) {
      state.viewed.add(item.id);
      viewedChanged = true;
    }
    for (const uk of getUniqueUrlKeys(item)) {
      if (!state.viewedUrls.has(uk)) {
        state.viewedUrls.add(uk);
        urlsChanged = true;
      }
    }
    const existingPrice = getViewedPrice(item);
    if (existingPrice !== null) {
      for (const k of getViewedPriceKeys(item)) {
        if (state.viewedPrices[k] !== existingPrice) {
          state.viewedPrices[k] = existingPrice;
          pricesChanged = true;
        }
      }
    }
  }
  if (viewedChanged) saveSet(STORAGE_VIEWED, state.viewed);
  if (urlsChanged) saveSet(STORAGE_VIEWED_URLS, state.viewedUrls);
  if (pricesChanged) saveViewedPrices();
}

function seedLegacyViewedPrices(newlySyncedSavedKeys = null) {
  let changed = false;
  for (const item of state.listings) {
    const itemSaved = isSaved(item);
    const itemViewed = hasViewedItem(item);
    if (!itemViewed && !itemSaved) continue;
    if (getViewedPrice(item) !== null) continue;
    const isNewlySyncedSaved = Boolean(
      newlySyncedSavedKeys && newlySyncedSavedKeys.size > 0 && hasItemInSet(newlySyncedSavedKeys, item)
    );
    if (isPriceDrop(item) && item.is_new_today && !isNewlySyncedSaved) continue;
    const price = Number(item.price);
    if (!Number.isFinite(price) || price <= 0) continue;
    for (const k of getViewedPriceKeys(item)) {
      if (state.viewedPrices[k] !== price) {
        state.viewedPrices[k] = price;
        changed = true;
      }
    }
  }
  if (changed) saveViewedPrices();
}

function hasUnseenPriceDrop(item) {
  if (!item || isHidden(item) || !isPriceDrop(item)) return false;
  const curPrice = Number(item.price);
  if (!Number.isFinite(curPrice) || curPrice <= 0) return false;
  const prevPrice = getViewedPrice(item);
  if (prevPrice !== null) return curPrice < prevPrice;
  if (item.is_new_today && (hasViewedItem(item) || isSaved(item))) return true;
  return false;
}

function isViewed(item) {
  return hasViewedItem(item) && !hasUnseenPriceDrop(item);
}

function isSeenOrInteracted(item) {
  if (isHidden(item)) return true;
  if (hasUnseenPriceDrop(item)) return false;
  return isViewed(item) || isSaved(item) || hasComment(item);
}

function effectiveNewDate(item) {
  if (!item) return "";
  if (isPriceDrop(item)) {
    if (item.is_new_today && state.meta && state.meta.updated_date) {
      return String(state.meta.updated_date);
    }
    return String(item.status_updated || item.last_seen || item.first_seen || "");
  }
  return String(item.first_seen || "");
}

function countOrphanSavedIds() {
  if (!state.saved.size || !state.listings.length) return 0;
  const known = new Set();
  for (const item of state.listings) {
    for (const k of getItemKeys(item)) known.add(k);
  }
  const rawOrphans = [];
  for (const rawId of state.saved) {
    if (typeof rawId !== "string") continue;
    const id = rawId.trim();
    if (!id || known.has(id) || state.hidden.has(id)) continue;
    rawOrphans.push(id);
  }
  if (!rawOrphans.length) return 0;
  const deduped = new Set();
  const specificAddrPrefixes = new Set();
  for (const id of rawOrphans) {
    if (id.startsWith("addr:")) {
      const hashIdx = id.indexOf(" #");
      if (hashIdx > 5) specificAddrPrefixes.add(id.slice(0, hashIdx));
    }
  }
  for (const id of rawOrphans) {
    if (id.startsWith("url:")) {
      deduped.add(id.split("?")[0].split("#")[0]);
    } else if (id.startsWith("addr:") && !id.includes(" #") && specificAddrPrefixes.has(id)) {
      continue;
    } else {
      deduped.add(id);
    }
  }
  return deduped.size;
}

function prefersReducedMotion() {
  return typeof window !== "undefined" &&
    window.matchMedia &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

function loadJson(key, fallback) {
  try {
    const raw = localStorage.getItem(key);
    if (!raw) return fallback;
    const parsed = JSON.parse(raw);
    if (Array.isArray(fallback)) {
      return Array.isArray(parsed) ? parsed : fallback;
    }
    return parsed ?? fallback;
  } catch {
    return fallback;
  }
}

function isQuotaExceededError(err) {
  if (!err) return false;
  return (
    err.name === "QuotaExceededError" ||
    err.name === "NS_ERROR_DOM_QUOTA_REACHED" ||
    err.code === 22 ||
    err.code === 1014 ||
    /quota/i.test(`${err.name || ""} ${err.message || ""}`)
  );
}

function pruneViewedForQuota(forceTrimHalf = false) {
  let changed = false;
  if (!forceTrimHalf && state.listings.length > 0 && state.viewed.size > 0) {
    const activeKeys = new Set();
    for (const item of state.listings) {
      for (const k of getItemKeys(item)) activeKeys.add(k);
    }
    const pruned = new Set();
    for (const id of state.viewed) {
      if (activeKeys.has(id)) pruned.add(id);
    }
    if (pruned.size < state.viewed.size) {
      state.viewed = pruned;
      changed = true;
    }
  }
  if ((forceTrimHalf || !changed) && state.viewed.size > 0) {
    const arr = Array.from(state.viewed);
    const keepFrom = arr.length > 1 ? Math.ceil(arr.length / 2) : arr.length;
    state.viewed = new Set(arr.slice(keepFrom));
    changed = true;
  }
  if (changed) {
    const activeUrlKeys = new Set();
    for (const item of state.listings) {
      if (hasItemInSet(state.viewed, item) || isSaved(item)) {
        for (const uk of getUniqueUrlKeys(item)) activeUrlKeys.add(uk);
      }
    }
    const prunedUrls = new Set();
    for (const uk of state.viewedUrls) {
      if (activeUrlKeys.has(uk)) prunedUrls.add(uk);
    }
    state.viewedUrls = prunedUrls;
    const keepKeys = new Set([...state.viewed, ...state.saved, ...state.viewedUrls]);
    for (const k of Object.keys(state.viewedPrices)) {
      if (!keepKeys.has(k)) delete state.viewedPrices[k];
    }
    try {
      if (state.viewed.size === 0) {
        localStorage.removeItem(STORAGE_VIEWED);
      } else {
        localStorage.setItem(STORAGE_VIEWED, JSON.stringify(Array.from(state.viewed)));
      }
      if (state.viewedUrls.size === 0) {
        localStorage.removeItem(STORAGE_VIEWED_URLS);
      } else {
        localStorage.setItem(STORAGE_VIEWED_URLS, JSON.stringify(Array.from(state.viewedUrls)));
      }
      if (Object.keys(state.viewedPrices).length === 0) {
        localStorage.removeItem(STORAGE_VIEWED_PRICES);
      } else {
        localStorage.setItem(STORAGE_VIEWED_PRICES, JSON.stringify(state.viewedPrices));
      }
    } catch {
      try {
        localStorage.removeItem(STORAGE_VIEWED);
        localStorage.removeItem(STORAGE_VIEWED_URLS);
        localStorage.removeItem(STORAGE_VIEWED_PRICES);
      } catch {}
    }
  }
  return changed;
}

function safeLocalStorageSet(key, value) {
  try {
    localStorage.setItem(key, value);
    return true;
  } catch (err) {
    if (!isQuotaExceededError(err)) return false;
    pruneViewedForQuota(false);
    const retryVal = key === STORAGE_VIEWED ? JSON.stringify(Array.from(state.viewed)) : value;
    try {
      localStorage.setItem(key, retryVal);
      return true;
    } catch (err2) {
      if (isQuotaExceededError(err2) && state.viewed.size > 0) {
        pruneViewedForQuota(true);
        const retryVal2 = key === STORAGE_VIEWED ? JSON.stringify(Array.from(state.viewed)) : value;
        try {
          localStorage.setItem(key, retryVal2);
          return true;
        } catch {}
      }
      return false;
    }
  }
}

function saveSet(key, setObj) {
  safeLocalStorageSet(key, JSON.stringify(Array.from(setObj)));
}

function loadUpdatedAt() {
  const val = loadJson(STORAGE_SHARED_UPDATED_AT, 0);
  const num = typeof val === "number" ? val : typeof val === "string" ? Number(val) : 0;
  return Number.isFinite(num) && num > 0 ? num : 0;
}

function persistLocalUpdatedAt(ts) {
  const num = Number(ts);
  if (!Number.isFinite(num) || num <= 0) return;
  localUpdatedAt = Math.max(localUpdatedAt, num);
  safeLocalStorageSet(STORAGE_SHARED_UPDATED_AT, JSON.stringify(localUpdatedAt));
}

function setsEqual(a, b) {
  if (a.size !== b.size) return false;
  for (const v of a) {
    if (!b.has(v)) return false;
  }
  return true;
}

function persistPendingSyncOps() {
  safeLocalStorageSet(STORAGE_PENDING_OPS, JSON.stringify(pendingSyncOps));
}

function applyPendingOpsToState(savedSet, hiddenSet, commentsMap, ops) {
  for (const op of ops) {
    if (!op || !op.id) continue;
    const keys = Array.isArray(op.keys) && op.keys.length ? op.keys : [op.id];
    if (op.field === "saved") {
      if (op.add) {
        savedSet.add(op.id);
        keys.forEach((k) => hiddenSet.delete(k));
      } else {
        keys.forEach((k) => savedSet.delete(k));
      }
    } else if (op.field === "hidden") {
      if (op.add) {
        hiddenSet.add(op.id);
        keys.forEach((k) => savedSet.delete(k));
      } else {
        keys.forEach((k) => hiddenSet.delete(k));
      }
    } else if (op.field === "comment" && commentsMap && typeof commentsMap === "object") {
      keys.forEach((k) => delete commentsMap[k]);
      const cleanText = normalizeCommentText(op.text);
      if (cleanText) {
        commentsMap[op.id] = {
          text: cleanText,
          updated_at: Number(op.ts) || Date.now(),
        };
      }
    }
  }
}

function applyPendingOpsToSets(savedSet, hiddenSet, ops) {
  applyPendingOpsToState(savedSet, hiddenSet, null, ops);
}

async function fetchWithTimeout(url, options = {}, timeoutMs = 8000) {
  const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
  const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : null;
  try {
    const opts = controller ? { ...options, signal: controller.signal } : options;
    return await fetch(url, opts);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

async function fetchRemoteSharedState(maxRetries = 1) {
  let lastErr = null;
  for (let attempt = 0; attempt <= maxRetries; attempt += 1) {
    try {
      const res = await fetchWithTimeout(`${SHARED_STATE_URL}?t=${Date.now()}`, { cache: "no-store" }, 8000);
      if (!res.ok) {
        const err = new Error(`HTTP ${res.status}`);
        err.status = res.status;
        throw err;
      }
      const txt = (await res.text()).trim();
      if (!txt) return { _empty: true, _unparseable: false, saved: [], hidden: [], comments: {}, updated_at: 0 };
      let data;
      try {
        data = JSON.parse(txt);
      } catch {
        return { _empty: true, _unparseable: true, saved: [], hidden: [], comments: {}, updated_at: 0 };
      }
      if (!data || typeof data !== "object" || Array.isArray(data)) {
        return { _empty: true, _unparseable: true, saved: [], hidden: [], comments: {}, updated_at: 0 };
      }
      if (Object.keys(data).length === 0) {
        return { _empty: true, _unparseable: false, saved: [], hidden: [], comments: {}, updated_at: 0 };
      }
      return {
        _empty: false,
        _unparseable: false,
        saved: Array.isArray(data.saved) ? data.saved.filter((x) => typeof x === "string" && x.trim()).map((x) => x.trim()) : [],
        hidden: Array.isArray(data.hidden) ? data.hidden.filter((x) => typeof x === "string" && x.trim()).map((x) => x.trim()) : [],
        comments: normalizeCommentMap(data.comments),
        updated_at: Number(data.updated_at) || 0,
      };
    } catch (err) {
      lastErr = err;
      const isNonRetryable4xx =
        err && typeof err.status === "number" && err.status >= 400 && err.status < 500 && err.status !== 408 && err.status !== 429;
      if (attempt < maxRetries && !isNonRetryable4xx) {
        await new Promise((r) => setTimeout(r, 250));
        continue;
      }
      throw err;
    }
  }
  throw lastErr || new Error("Failed to fetch shared state");
}

async function pushSharedSnapshot(savedSet, hiddenSet, commentsMap = state.comments, maxRetries = 2) {
  const ts = Date.now();
  const payload = JSON.stringify({
    saved: Array.from(savedSet),
    hidden: Array.from(hiddenSet),
    comments: normalizeCommentMap(commentsMap),
    updated_at: ts,
  });
  let lastErr = null;
  for (let attempt = 0; attempt <= maxRetries; attempt += 1) {
    try {
      const res = await fetchWithTimeout(
        SHARED_STATE_URL,
        {
          method: "POST",
          headers: { "Content-Type": "text/plain" },
          body: payload,
        },
        8000
      );
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      persistLocalUpdatedAt(ts);
      return;
    } catch (err) {
      lastErr = err;
      if (attempt < maxRetries) {
        await new Promise((r) => setTimeout(r, 200 * (attempt + 1)));
      }
    }
  }
  throw lastErr || new Error("Failed to sync shared state");
}

function pullSharedState(isInitial = false) {
  if (sharedPendingOpsCount > 0 || pullInFlight) return Promise.resolve();
  pullInFlight = true;
  sharedWriteQueue = sharedWriteQueue
    .then(async () => {
      if (sharedPendingOpsCount > 0) return;
      try {
        const remote = await fetchRemoteSharedState();
        if (sharedPendingOpsCount > 0) return;
        if (!remote || remote._unparseable) {
          // Corrupt/unparseable 200 OK from textdb.dev: fail closed and keep local state intact
          return;
        }
        if (remote._empty && (localUpdatedAt > 0 || pendingSyncOps.length === 0)) {
          // Transient empty 200 OK after prior sync, or nothing queued to flush: fail closed
          return;
        }
        const remoteSaved = remote._empty ? new Set(state.saved) : new Set(remote.saved);
        const remoteHidden = remote._empty ? new Set(state.hidden) : new Set(remote.hidden);
        const remoteComments = remote._empty ? cloneComments(state.comments) : normalizeCommentMap(remote.comments);
        const remoteUpdatedAt = Number(remote.updated_at) || 0;

        if (pendingSyncOps.length > 0) {
          const opsSnapshot = pendingSyncOps.slice();
          opsSnapshot.forEach((o) => inFlightSyncOps.add(o));
          try {
            applyPendingOpsToState(remoteSaved, remoteHidden, remoteComments, opsSnapshot);
            await pushSharedSnapshot(remoteSaved, remoteHidden, remoteComments);
            const flushed = new Set(opsSnapshot);
            pendingSyncOps = pendingSyncOps.filter((x) => !flushed.has(x));
            persistPendingSyncOps();
          } finally {
            opsSnapshot.forEach((o) => inFlightSyncOps.delete(o));
          }
          const mergedSaved = new Set(remoteSaved);
          const mergedHidden = new Set(remoteHidden);
          const mergedComments = cloneComments(remoteComments);
          if (pendingSyncOps.length > 0) {
            applyPendingOpsToState(mergedSaved, mergedHidden, mergedComments, pendingSyncOps);
          }
          if (sharedPendingOpsCount > 0) return;
          const prevSaved = new Set(state.saved);
          const changed =
            !setsEqual(state.saved, mergedSaved) ||
            !setsEqual(state.hidden, mergedHidden) ||
            !commentsEqual(state.comments, mergedComments);
          state.saved = mergedSaved;
          state.hidden = mergedHidden;
          state.comments = mergedComments;
          saveSet(STORAGE_SAVED, state.saved);
          saveSet(STORAGE_HIDDEN, state.hidden);
          saveComments();
          const addedSaved = new Set();
          for (const k of mergedSaved) {
            if (!prevSaved.has(k)) addedSaved.add(k);
          }
          if (state.listings.length && addedSaved.size > 0) {
            seedLegacyViewedPrices(addedSaved);
          }
          if (changed && state.listings.length) {
            applyFilters(false);
            if (state.drawerId) {
              updateDrawerHeaderButtons();
              syncDrawerNoteFromState();
            }
          }
          return;
        }

        // On first sync against a brand-new empty bucket (updated_at === 0), seed remote cleanly
        if (
          isInitial &&
          remoteSaved.size === 0 &&
          remoteHidden.size === 0 &&
          !hasAnyComments(remoteComments) &&
          remoteUpdatedAt === 0 &&
          (state.saved.size > 0 || state.hidden.size > 0 || hasAnyComments(state.comments))
        ) {
          await pushSharedSnapshot(state.saved, state.hidden, state.comments);
          return;
        }

        // Never wipe non-empty local state on an empty/uninitialized or stale empty response;
        // only apply an intentional remote clear when remote.updated_at > localUpdatedAt with explicit JSON
        if (
          remoteSaved.size === 0 &&
          remoteHidden.size === 0 &&
          !hasAnyComments(remoteComments) &&
          (state.saved.size > 0 || state.hidden.size > 0 || hasAnyComments(state.comments)) &&
          (remoteUpdatedAt === 0 || remoteUpdatedAt <= localUpdatedAt)
        ) {
          return;
        }

        if (sharedPendingOpsCount > 0 || pendingSyncOps.length > 0) return;
        if (remoteUpdatedAt > 0) {
          persistLocalUpdatedAt(remoteUpdatedAt);
        }
        const prevSaved = new Set(state.saved);
        const changed =
          !setsEqual(state.saved, remoteSaved) ||
          !setsEqual(state.hidden, remoteHidden) ||
          !commentsEqual(state.comments, remoteComments);
        if (changed) {
          state.saved = remoteSaved;
          state.hidden = remoteHidden;
          state.comments = remoteComments;
          saveSet(STORAGE_SAVED, state.saved);
          saveSet(STORAGE_HIDDEN, state.hidden);
          saveComments();
          const addedSaved = new Set();
          for (const k of remoteSaved) {
            if (!prevSaved.has(k)) addedSaved.add(k);
          }
          if (state.listings.length && addedSaved.size > 0) {
            seedLegacyViewedPrices(addedSaved);
          }
          if (state.listings.length) {
            applyFilters(false);
            if (state.drawerId) {
              updateDrawerHeaderButtons();
              syncDrawerNoteFromState();
            }
          }
        }
      } catch {
        // Offline or transient failure: localStorage remains source of truth until next poll
      }
    })
    .finally(() => {
      pullInFlight = false;
    });
  return sharedWriteQueue;
}

function canCoalesceOp(prev, next) {
  if (!prev || !next || inFlightSyncOps.has(prev)) return false;
  if (prev.id !== next.id) return false;
  const prevKeys = Array.isArray(prev.keys) && prev.keys.length ? prev.keys : [prev.id];
  const nextKeys = new Set(Array.isArray(next.keys) && next.keys.length ? next.keys : [next.id]);
  if (!prevKeys.every((k) => nextKeys.has(k))) return false;
  if (prev.field === "comment" || next.field === "comment") {
    return prev.field === "comment" && next.field === "comment";
  }
  if (next.add) return true;
  return prev.field === next.field && prev.add === next.add;
}

function mutateSharedState(field, id, value, keys = null) {
  const itemKeys = Array.isArray(keys) && keys.length ? keys : [id];
  const op =
    field === "comment"
      ? {
          field: "comment",
          id,
          keys: itemKeys,
          text: normalizeCommentText(value),
          ts: Date.now(),
        }
      : {
          field,
          id,
          keys: itemKeys,
          add: Boolean(value),
          ts: Date.now(),
        };
  while (pendingSyncOps.length > 0 && canCoalesceOp(pendingSyncOps[pendingSyncOps.length - 1], op)) {
    pendingSyncOps.pop();
  }
  pendingSyncOps.push(op);
  persistPendingSyncOps();
  sharedPendingOpsCount += 1;

  sharedWriteQueue = sharedWriteQueue
    .then(async () => {
      if (!pendingSyncOps.includes(op)) {
        return;
      }
      let remote;
      try {
        remote = await fetchRemoteSharedState();
      } catch {
        // Never overwrite remote state when GET fails; keep pendingSyncOps for next successful GET
        showToast("Offline - saved locally, will sync");
        if (field === "comment" && state.drawerId === id) {
          setDrawerNoteStatus("Saved locally (offline)");
        }
        return;
      }

      if (
        !remote ||
        (remote._empty &&
          (remote._unparseable ||
            localUpdatedAt > 0 ||
            state.saved.size > 0 ||
            state.hidden.size > 0 ||
            hasAnyComments(state.comments)))
      ) {
        showToast("Offline - saved locally, will sync");
        if (field === "comment" && state.drawerId === id) {
          setDrawerNoteStatus("Saved locally (offline)");
        }
        return;
      }

      const opsSnapshot = pendingSyncOps.slice();
      if (!opsSnapshot.length) return;
      opsSnapshot.forEach((o) => inFlightSyncOps.add(o));

      const nextSaved = remote._empty ? new Set(state.saved) : new Set(remote.saved);
      const nextHidden = remote._empty ? new Set(state.hidden) : new Set(remote.hidden);
      const nextComments = remote._empty ? cloneComments(state.comments) : normalizeCommentMap(remote.comments);
      applyPendingOpsToState(nextSaved, nextHidden, nextComments, opsSnapshot);

      try {
        await pushSharedSnapshot(nextSaved, nextHidden, nextComments);
        const flushed = new Set(opsSnapshot);
        pendingSyncOps = pendingSyncOps.filter((x) => !flushed.has(x));
        persistPendingSyncOps();
        const mergedSaved = new Set(nextSaved);
        const mergedHidden = new Set(nextHidden);
        const mergedComments = cloneComments(nextComments);
        if (pendingSyncOps.length > 0) {
          applyPendingOpsToState(mergedSaved, mergedHidden, mergedComments, pendingSyncOps);
        }
        const savedOrHiddenChanged =
          !setsEqual(state.saved, mergedSaved) || !setsEqual(state.hidden, mergedHidden);
        const commentsChanged = !commentsEqual(state.comments, mergedComments);
        state.saved = mergedSaved;
        state.hidden = mergedHidden;
        state.comments = mergedComments;
        saveSet(STORAGE_SAVED, state.saved);
        saveSet(STORAGE_HIDDEN, state.hidden);
        saveComments();
        if (savedOrHiddenChanged || (commentsChanged && !(state.unseenOnly && !state.savedOnly && state.drawerId === id))) {
          applyFilters(false);
          if (state.drawerId) {
            updateDrawerHeaderButtons();
            syncDrawerNoteFromState();
          }
        } else {
          if (commentsChanged && state.drawerId) {
            const cardEl = document.querySelector(`.card[data-id="${CSS.escape(state.drawerId)}"]`);
            const curItem = state.listingById.get(state.drawerId);
            if (cardEl && curItem) patchCardElementInPlace(cardEl, curItem);
          }
          updateHeaderCounts();
          if (state.drawerId) {
            updateDrawerHeaderButtons();
            syncDrawerNoteFromState();
          }
        }
        if (field === "comment" && state.drawerId === id && !noteSaveTimer) {
          setDrawerNoteStatus(op.text ? "Saved" : "Cleared", true);
        }
      } catch {
        showToast("Sync error - saved locally, will retry");
        if (field === "comment" && state.drawerId === id) {
          setDrawerNoteStatus("Saved locally (retrying)");
        }
      } finally {
        opsSnapshot.forEach((o) => inFlightSyncOps.delete(o));
      }
    })
    .finally(() => {
      sharedPendingOpsCount = Math.max(0, sharedPendingOpsCount - 1);
    });

  return sharedWriteQueue;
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
  if (n >= 1000) return `$${(n / 1000).toFixed(1)}K`;
  return `$${n.toLocaleString()}`;
}

function shortAddress(addr) {
  return String(addr || "")
    .replace(/,?\s*San Francisco,?\s*CA\s*\d{0,5}/i, "")
    .trim();
}

function safePhotoSrc(url) {
  const s = String(url ?? "").replace(/[\u0000-\u001F\u007F]+/g, "").trim();
  if (!s) return "";
  if (/^https?:\/\/[^/\s]/i.test(s)) return s;
  if (/^data:image\/(?:png|jpe?g|webp|gif|avif);base64,[a-z0-9+/=\s]+$/i.test(s)) return s;
  if (!/^[/\\]{2}/.test(s) && !s.startsWith("\\") && !/^[a-z][a-z0-9+.-]*:/i.test(s)) return s;
  return "";
}

function getPhotos(item) {
  if (!item || !Array.isArray(item.images)) return [];
  return item.images.map(safePhotoSrc).filter(Boolean);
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

function safeHref(url) {
  const s = String(url ?? "").replace(/[\u0000-\u001F\u007F]+/g, "").trim();
  return /^https?:\/\/[^/\s]/i.test(s) ? s : "#";
}

function normalizeSource(raw) {
  const s = String(raw || "").trim();
  if (!s) return "";
  if (/^craigslist(?:\s+sf)?$/i.test(s)) return "Craigslist";
  if (/^zillow(?:\s+sf)?$/i.test(s)) return "Zillow";
  if (/^trulia(?:\s+sf)?$/i.test(s)) return "Trulia";
  if (/^redfin(?:\s+sf)?$/i.test(s)) return "Redfin";
  if (/^apartments\.com$/i.test(s)) return "Apartments.com";
  if (/^hotpads$/i.test(s)) return "HotPads";
  if (/^padmapper$/i.test(s)) return "PadMapper";
  if (/^zumper$/i.test(s)) return "Zumper";
  if (/^compass(?:\s+sf(?:\s+rentals)?)?$/i.test(s)) return "Compass";
  if (/^corcoran(?:\s+sf(?:\s+rentals)?)?$/i.test(s)) return "Corcoran";
  if (/^(?:sfaa\s+)?myintellirent(?:\s*\([^)]*\))?$/i.test(s)) return "MyIntellirent";
  if (/^greystar\s*\([^)]*\)$/i.test(s)) return "Greystar";
  if (/\(sightmap\)$/i.test(s)) return "SightMap";
  if (/^meridian management(?:\s+group)?$/i.test(s)) return "Meridian Management";
  return s;
}

function dedupListingLinks(urls) {
  const out = [];
  const seen = new Set();
  for (const u of urls || []) {
    if (!u || !u.url) continue;
    const href = safeHref(u.url);
    if (href === "#") continue;
    const label = normalizeSource(u.source) || "Link";
    const key = label.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push({ ...u, url: href, label });
  }
  return out;
}

function getListingSources(item) {
  const sources = [];
  const seen = new Set();
  if (item && Array.isArray(item.urls)) {
    item.urls.forEach((u) => {
      const s = normalizeSource(u && u.source ? u.source : "");
      if (s && !seen.has(s)) {
        seen.add(s);
        sources.push(s);
      }
    });
  }
  if (item && item.source) {
    const s = normalizeSource(item.source);
    if (s && !seen.has(s)) {
      seen.add(s);
      sources.push(s);
    }
  }
  return sources;
}

function showToast(msg) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), 2200);
}

function getTierNum(item) {
  const raw = String(item?.neighborhood_tier || "").trim();
  const m = raw.match(/tier\s*([1-4])/i);
  return m ? Number(m[1]) : 2;
}

function getTierClass(item) {
  return `tier-${getTierNum(item)}`;
}

function createClusterIcon(cluster) {
  const count = cluster.getChildCount();
  const children = cluster.getAllChildMarkers();
  const hasSaved = children.some((m) => m.options && m.options._isSaved);
  const unviewed = children.filter((m) => !(m.options && m.options._isViewed));
  const allViewed = children.length > 0 && unviewed.length === 0;
  const bestTier = unviewed.length > 0
    ? unviewed.reduce((min, m) => Math.min(min, (m.options && m.options._tierNum) || (m.options && m.options._isTier1 ? 1 : 2)), 4)
    : 2;
  let isSameBuilding = false;
  if (children.length > 1) {
    let minLat = Infinity, maxLat = -Infinity, minLng = Infinity, maxLng = -Infinity;
    for (const m of children) {
      const ll = m.getLatLng();
      if (ll.lat < minLat) minLat = ll.lat;
      if (ll.lat > maxLat) maxLat = ll.lat;
      if (ll.lng < minLng) minLng = ll.lng;
      if (ll.lng > maxLng) maxLng = ll.lng;
    }
    isSameBuilding = (maxLat - minLat) < 0.0005 && (maxLng - minLng) < 0.0005;
  }
  const size = count >= 20 ? 38 : count >= 10 ? 34 : 30;
  const cls = hasSaved
    ? "sf-cluster is-saved"
    : allViewed
      ? "sf-cluster is-viewed"
      : `sf-cluster tier-${bestTier}`;
  const buildingCls = isSameBuilding ? " is-building" : "";
  return L.divIcon({
    html: `<div class="${cls}${buildingCls}" style="width:${size}px;height:${size}px" title="${isSameBuilding ? `${count} units in same building` : `${count} listings`}">${count}</div>`,
    className: "sf-cluster-wrap",
    iconSize: L.point(size, size),
    iconAnchor: L.point(size / 2, size / 2),
  });
}

function isMapVisible() {
  if (!map || state.view === "list") return false;
  const mapEl = document.getElementById("map");
  return Boolean(mapEl && mapEl.offsetWidth > 0 && mapEl.offsetHeight > 0);
}

function syncMapViewportSize() {
  if (!map || !isMapVisible()) return;
  const mapEl = document.getElementById("map");
  const curSize = typeof map.getSize === "function" ? map.getSize() : null;
  const needsInvalidate =
    !mapEl ||
    !curSize ||
    curSize.x !== mapEl.clientWidth ||
    curSize.y !== mapEl.clientHeight;
  if (needsInvalidate) {
    runWithSuppressedMapFilter(() => {
      map.invalidateSize(false);
    }, 500, "once");
  }
  if (pendingMapRefit && !state.filterByMap) {
    pendingMapRefit = false;
    const coords = [];
    markersById.forEach(({ marker }) => {
      const ll = marker.getLatLng();
      if (ll && Number.isFinite(ll.lat) && Number.isFinite(ll.lng)) {
        coords.push([ll.lat, ll.lng]);
      }
    });
    if (coords.length > 0) {
      runWithSuppressedMapFilter(() => {
        map.fitBounds(coords, { padding: [36, 36], maxZoom: 15, animate: false });
      }, 500, "once");
    }
  }
  captureValidMapBounds();
}

function captureValidMapBounds() {
  if (!isMapVisible()) return state.lastValidMapBounds;
  const b = map.getBounds();
  if (b && typeof b.isValid === "function" && b.isValid()) {
    const latSpan = Math.abs(b.getNorth() - b.getSouth());
    const lngSpan = Math.abs(b.getEast() - b.getWest());
    if (latSpan > 1e-6 && lngSpan > 1e-6) {
      state.lastValidMapBounds = b;
      return b;
    }
  }
  return state.lastValidMapBounds;
}

function initMap() {
  map = L.map("map", {
    center: [37.77, -122.437],
    zoom: 13,
    maxZoom: 20,
    zoomControl: true,
    zoomDelta: 0.5,
    zoomSnap: 0,
    zoomAnimation: false,
    fadeAnimation: false,
    markerZoomAnimation: false,
    scrollWheelZoom: false,
    preferCanvas: false,
  });

  const primaryTiles = L.tileLayer(
    "https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}",
    {
      attribution: "Tiles &copy; Esri",
      maxNativeZoom: 19,
      maxZoom: 20,
      keepBuffer: 4,
      updateWhenZooming: false,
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
        maxNativeZoom: 19,
        maxZoom: 20,
        keepBuffer: 4,
        updateWhenZooming: false,
      }).addTo(map);
    }
  });
  primaryTiles.addTo(map);

  if (typeof L.markerClusterGroup === "function") {
    markersLayer = L.markerClusterGroup({
      showCoverageOnHover: false,
      maxClusterRadius: (zoom) => (zoom >= 17 ? 56 : 42),
      spiderfyOnMaxZoom: true,
      disableClusteringAtZoom: 20,
      spiderfyDistanceMultiplier: 1.8,
      animate: false,
      animateAddingMarkers: false,
      iconCreateFunction: createClusterIcon,
    });
    markersLayer.on("animationend", syncActivePin);
    markersLayer.on("spiderfied", syncActivePin);
    markersLayer.on("unspiderfied", syncActivePin);
  } else {
    markersLayer = L.layerGroup();
  }
  markersLayer.addTo(map);
  beaconLayer = L.layerGroup().addTo(map);

  map.on("moveend", () => {
    if (!isMapVisible()) return;
    captureValidMapBounds();
    if (suppressMapFilter) {
      if (suppressMapFilterMode === "once") {
        suppressMapFilter = false;
        clearTimeout(suppressMapTimer);
      }
      return;
    }
    if (state.filterByMap) applyFilters(false);
  });
  map.on("zoomend", syncActivePin);
  map.on("click", closeFiltersPopover);
  map.on("dragstart", closeFiltersPopover);

  const mapEl = document.getElementById("map");
  if (mapEl) {
    let windowStartAt = 0;
    let windowZoomUsed = 0;
    let lastDir = 0;
    const MAX_ZOOM_PER_WINDOW = 0.65;
    const WINDOW_MS = 120;
    mapEl.addEventListener(
      "wheel",
      (e) => {
        e.preventDefault();
        let dy = e.deltaY;
        if (e.deltaMode === 1) dy *= 32;
        else if (e.deltaMode === 2) dy *= 320;
        if (!dy) return;

        const now = performance.now();
        const dir = dy < 0 ? 1 : -1;
        if (now - windowStartAt > WINDOW_MS || dir !== lastDir) {
          windowStartAt = now;
          windowZoomUsed = 0;
        }
        lastDir = dir;

        const absDy = Math.abs(dy);
        let rawStep;
        if (e.ctrlKey) {
          // Trackpad pinch-to-zoom (fine continuous scale)
          rawStep = Math.min(0.25, absDy * 0.01);
        } else if (absDy >= 48) {
          // Discrete mouse-wheel notch (e.g. 120px -> 0.24 level, ~4 smooth notches per 1.0 level)
          rawStep = Math.min(0.25, absDy * 0.002);
        } else {
          // Smooth trackpad two-finger scroll (continuous micro-steps)
          rawStep = Math.min(0.16, absDy * 0.0025);
        }

        const remaining = MAX_ZOOM_PER_WINDOW - windowZoomUsed;
        if (remaining <= 0.001) return;
        const step = Math.min(rawStep, remaining) * dir;

        const minZ = typeof map.getMinZoom === "function" ? map.getMinZoom() : 0;
        const maxZ = typeof map.getMaxZoom === "function" ? map.getMaxZoom() : 20;
        const currentZoom = map.getZoom();
        const targetZoom = Math.round(Math.max(minZ, Math.min(maxZ, currentZoom + step)) * 1000) / 1000;
        if (Math.abs(targetZoom - currentZoom) < 0.001) return;

        const pt = map.mouseEventToContainerPoint(e);
        const latLng = map.containerPointToLatLng(pt);
        map.setZoomAround(latLng, targetZoom, { animate: false });
        windowZoomUsed += Math.abs(targetZoom - currentZoom);
      },
      { passive: false }
    );
  }
  if (mapEl && typeof ResizeObserver !== "undefined") {
    new ResizeObserver(() => {
      if (!map || state.view === "list") return;
      if (mapEl.offsetWidth === 0 || mapEl.offsetHeight === 0) return;
      syncMapViewportSize();
    }).observe(mapEl);
  }
  captureValidMapBounds();
}

function checkFeature(item, flag) {
  if (flag === "in_unit_laundry") {
    const s = String(item.laundry || "").trim();
    if (!s || !/in[\s\-]?unit/i.test(s)) return false;
    if (/\b(?:no|not|none|without|verify|check|unknown|unclear|unconfirmed)\b/i.test(s)) {
      return false;
    }
    if (/\bconfirm\b[^.;|]{0,25}\bin[\s\-]?unit\b/i.test(s)) {
      return false;
    }
    if (/^(?:shared|on[\s\-]?site|building|common|coin)\b/i.test(s)) {
      const hasAffirmative =
        /(?:\+|and|with|plus)\s+in[\s\-]?unit\b/i.test(s) &&
        !/\b(?:if|vs\.?|or|confirm|possible|maybe|some\s+units)\b/i.test(s);
      if (!hasAffirmative) return false;
    }
    return true;
  }
  if (flag === "rent_control") {
    const s = String(item.rent_control || "").trim();
    if (!s) return false;
    if (/(?:exempt|costa[\s\-]?hawkins|\badus?\b|post[\s\-]?1979|new\s+construction|condo\s+exempt|single[\s\-]?family\s+exempt|\bno\b|\bnot\b|\bnone\b|unlikely|\bverify\b|\bcheck\b|\bunknown\b|\bunclear\b)/i.test(s)) {
      return false;
    }
    if (!/^(?:yes|rent[\s\-]?controlled)\b/i.test(s)) {
      if (/\blikely\b/i.test(s)) return false;
      return false;
    }
    const watchText = Array.isArray(item.watchouts)
      ? item.watchouts.map((w) => String(w ?? "")).join(" ")
      : String(item.watchouts || "");
    if (
      watchText &&
      (/\b(?:adus?|costa[\s\-]?hawkins|post[\s\-]?1979|new\s+construction)\b/i.test(watchText) ||
        /(?:rent[\s\-]?control(?:led)?|rent\s+ordinance|condo|single[\s\-]?family)[^.;|]{0,50}\bexempt\b|\bexempt\b[^.;|]{0,50}(?:from\s+(?:sf\s+)?rent|rent[\s\-]?control|rent\s+ordinance)/i.test(watchText) ||
        /\bnot\s+(?:subject\s+to\s+(?:sf\s+)?rent|rent[\s\-]?controlled)\b/i.test(watchText))
    ) {
      return false;
    }
    return true;
  }
  if (flag === "parking") {
    const s = String(item.parking || "").trim();
    if (!s) return false;
    if (/(?:no parking|\bnone\b|street(?: parking)? only|not available|unavailable)/i.test(s)) {
      return false;
    }
    if (/^(?:verify|check)\b|^street\s*\/\s*(?:verify|check)\b|check\s+building\s+garage\s+availability|^street\s+parking(?:\s*\([^)]*\))?$/i.test(s)) {
      return false;
    }
    return /(?:included|garage|carport|dedicated|available|assigned|off[\s\-]?street|spaces?|spot)/i.test(s);
  }
  if (flag === "outdoor") {
    const blob = [
      item.title,
      item.why_ranked_here,
      item.light_and_character,
      item.wfh_fit,
      item.all_in_note,
      Array.isArray(item.pros) ? item.pros.join(" ") : item.pros,
      item.notes,
    ]
      .filter(Boolean)
      .join(" ");
    return /\b(deck|patio|balcony|yard|backyard|garden|terrace|roof\s*deck|rooftop|courtyard|sun\s*room|solarium)\b/i.test(blob);
  }
  return false;
}

function matchesBeds(item, target) {
  if (target === "all") return true;
  const b = String(item.beds ?? "").toLowerCase();
  const isOneOrTwo = /\b1\s*[-–—,\/]\s*2\b/.test(b);
  if (target === "1") return b.startsWith("1") || isOneOrTwo;
  if (target === "2") return b.startsWith("2") || isOneOrTwo;
  return true;
}

function conciseCardNote(item) {
  const parts = [];
  if (isPriceDrop(item)) {
    const dropAmt = Number(item.price_drop_amount);
    parts.push(Number.isFinite(dropAmt) && dropAmt > 0 ? `Price drop -$${dropAmt.toLocaleString()}` : "Price drop");
  }
  const moveIn = String(item.move_in_date ?? "").trim();
  if (moveIn) {
    parts.push(/^avail/i.test(moveIn) ? moveIn : `Avail ${moveIn}`);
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
  if (isPriceDrop(item)) return true;
  if (state.meta && state.meta.updated_date && item.first_seen === state.meta.updated_date) return true;
  return false;
}

function itemMatchesFilters(item, { q = state.search.trim().toLowerCase(), bounds = null, showHidden = state.flags.has("show_dismissed"), ignoreNewOnly = false, ignoreUnseenOnly = false } = {}) {
  if (isHidden(item) && !showHidden) return false;
  if (state.savedOnly && !isSaved(item)) return false;
  if (!ignoreNewOnly && state.newOnly && !state.savedOnly && !isFromLatestScan(item)) return false;
  const keptForSessionScroll = state.sessionScrollSeenIds.has(item.id) && !isSaved(item) && !isHidden(item);
  if (!ignoreUnseenOnly && state.unseenOnly && !state.savedOnly && isSeenOrInteracted(item) && !keptForSessionScroll) return false;

  const priceNum = Number(item.price);
  if (state.maxPrice < 5500) {
    if (!item.price || !Number.isFinite(priceNum) || priceNum <= 0 || priceNum > state.maxPrice) return false;
  } else if (item.price && Number.isFinite(priceNum) && priceNum > state.maxPrice) {
    return false;
  }
  if (!matchesBeds(item, state.beds)) return false;

  if (state.tier === "Tier 1" && getTierNum(item) !== 1) return false;
  if (state.tier === "Tier 2" && getTierNum(item) > 2) return false;

  if (state.neighborhood !== "all" && String(item.neighborhood || "").trim() !== state.neighborhood) {
    return false;
  }
  if (state.source !== "all" && !getListingSources(item).includes(state.source)) {
    return false;
  }

  if (state.flags.has("price_drop") && !isPriceDrop(item)) return false;
  if (state.flags.has("in_unit_laundry") && !checkFeature(item, "in_unit_laundry")) return false;
  if (state.flags.has("rent_control") && !checkFeature(item, "rent_control")) return false;
  if (state.flags.has("parking") && !checkFeature(item, "parking")) return false;
  if (state.flags.has("outdoor") && !checkFeature(item, "outdoor")) return false;

  if (q) {
    const hay = [
      item.address,
      item.neighborhood,
      item.title,
      item.laundry,
      item.parking,
      item.wfh_fit,
      item.why_ranked_here,
      getCommentText(item),
      ...getListingSources(item),
    ]
      .filter(Boolean)
      .join(" ")
      .toLowerCase();
    if (!hay.includes(q)) return false;
  }

  if (bounds && (item.lat === null || item.lng === null || item.lat === "" || item.lng === "" || !Number.isFinite(Number(item.lat)) || !Number.isFinite(Number(item.lng)) || !bounds.contains([Number(item.lat), Number(item.lng)]))) {
    return false;
  }

  return true;
}

function applyFilters(refitMap = false) {
  const q = state.search.trim().toLowerCase();
  const bounds = state.filterByMap ? captureValidMapBounds() : null;
  const showHidden = state.flags.has("show_dismissed");
  const prevFiltered = state.filtered;

  const out = state.listings.filter((item) => itemMatchesFilters(item, { q, bounds, showHidden }));

  out.sort((a, b) => {
    if (state.sort === "price_asc") return (Number(a.price) || 99999) - (Number(b.price) || 99999);
    if (state.sort === "newest") {
      const d = effectiveNewDate(b).localeCompare(effectiveNewDate(a));
      return d !== 0 ? d : (Number(b.score) || 0) - (Number(a.score) || 0);
    }
    if (state.sort === "sqft_desc") return (Number(b.sqft) || 0) - (Number(a.sqft) || 0);
    if (state.sort === "ppsf_asc") {
      const aPrice = Number(a.price);
      const aSqft = Number(a.sqft);
      const bPrice = Number(b.price);
      const bSqft = Number(b.sqft);
      const aValid = Number.isFinite(aPrice) && aPrice > 0 && Number.isFinite(aSqft) && aSqft > 0;
      const bValid = Number.isFinite(bPrice) && bPrice > 0 && Number.isFinite(bSqft) && bSqft > 0;
      if (aValid && bValid) {
        const diff = aPrice / aSqft - bPrice / bSqft;
        if (Math.abs(diff) > 1e-9) return diff;
      } else if (aValid !== bValid) {
        return aValid ? -1 : 1;
      }
      return (Number(b.score) || 0) - (Number(a.score) || 0);
    }
    const sd = (Number(b.score) || 0) - (Number(a.score) || 0);
    return sd !== 0 ? sd : (Number(a.price) || 99999) - (Number(b.price) || 99999);
  });

  if (state.drawerId) {
    const newIdx = out.findIndex((item) => item.id === state.drawerId);
    if (newIdx >= 0) {
      state.drawerLastIdx = newIdx;
    } else {
      const oldIdx = prevFiltered.findIndex((item) => item.id === state.drawerId);
      if (oldIdx >= 0) {
        const outIdxById = new Map(out.map((item, i) => [item.id, i]));
        let anchor = -1;
        for (let i = oldIdx + 1; i < prevFiltered.length; i += 1) {
          const match = outIdxById.get(prevFiltered[i].id);
          if (match !== undefined) {
            anchor = match;
            break;
          }
        }
        if (anchor < 0) {
          for (let i = oldIdx - 1; i >= 0; i -= 1) {
            const match = outIdxById.get(prevFiltered[i].id);
            if (match !== undefined) {
              anchor = match + 1;
              break;
            }
          }
        }
        state.drawerLastIdx = anchor >= 0 ? anchor : Math.min(Math.max(state.drawerLastIdx, 0), out.length);
      } else {
        state.drawerLastIdx = Math.min(Math.max(state.drawerLastIdx, 0), out.length);
      }
    }
  }

  state.filtered = out;
  if (state.activeId && !out.some((item) => item.id === state.activeId)) {
    state.activeId = state.drawerId && out.some((item) => item.id === state.drawerId) ? state.drawerId : null;
  }
  updateHeaderCounts();
  renderCards();
  renderMarkers(refitMap);
  if (state.drawerId) updateDrawerNav();
}

function updateHeaderCounts() {
  const showHidden = state.flags.has("show_dismissed");
  const activeNewCount = state.listings.filter(
    (item) => !isHidden(item) && isFromLatestScan(item)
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

  const activeUnseenCount = state.listings.filter(
    (item) => !isSeenOrInteracted(item)
  ).length;
  const unseenOnlyBtn = document.getElementById("unseen-only-btn");
  const unseenOnlyBadge = document.getElementById("unseen-only-count");
  if (unseenOnlyBtn) {
    unseenOnlyBtn.setAttribute("aria-pressed", String(state.unseenOnly && !state.savedOnly));
  }
  if (unseenOnlyBadge) {
    unseenOnlyBadge.textContent = activeUnseenCount ? `(${activeUnseenCount})` : "";
    unseenOnlyBadge.classList.toggle("hidden", activeUnseenCount === 0);
  }

  const activeSavedCount = state.listings.filter((item) => isSaved(item) && !isHidden(item)).length;
  const orphanSavedCount = countOrphanSavedIds();
  const savedBtn = document.getElementById("starred-btn");
  const savedBadge = document.getElementById("starred-count");
  if (savedBadge) {
    savedBadge.textContent = activeSavedCount ? `(${activeSavedCount})` : "";
    savedBadge.classList.toggle("hidden", activeSavedCount === 0);
  }
  if (savedBtn) {
    savedBtn.title = orphanSavedCount > 0
      ? `${activeSavedCount} active saved (${orphanSavedCount} delisted)`
      : "Show saved apartments";
  }

  const activeHiddenCount = state.listings.filter((item) => isHidden(item)).length;
  const dismissedCountEl = document.getElementById("dismissed-count");
  if (dismissedCountEl) dismissedCountEl.textContent = String(activeHiddenCount);
  document.getElementById("copy-starred-btn")?.classList.toggle("hidden", activeSavedCount === 0);

  let extraFilters = state.flags.size;
  if (state.tier !== "all") extraFilters += 1;
  if (state.neighborhood !== "all") extraFilters += 1;
  if (state.source !== "all") extraFilters += 1;
  if (state.sort !== "score") extraFilters += 1;
  const fc = document.getElementById("filters-count");
  if (fc) {
    fc.textContent = extraFilters ? `(${extraFilters})` : "";
    fc.classList.toggle("hidden", extraFilters === 0);
  }
  document.getElementById("filters-btn")?.classList.toggle("has-active", extraFilters > 0);

  const totalVisible = state.listings.filter((item) => showHidden || !isHidden(item)).length;
  const updated = state.meta.updated_date ? ` · Updated ${state.meta.updated_date}` : "";
  const summaryEl = document.getElementById("result-summary");
  if (summaryEl) {
    if (state.newOnly && state.unseenOnly && !state.savedOnly) {
      const remainingUnseen = state.filtered.filter((item) => !isSeenOrInteracted(item)).length;
      summaryEl.textContent =
        `${remainingUnseen} new & not seen (${totalVisible} total)${updated}`;
    } else if (state.newOnly && !state.savedOnly) {
      summaryEl.textContent =
        `${state.filtered.length} new from last scan (${totalVisible} total)${updated}`;
    } else if (state.unseenOnly && !state.savedOnly) {
      const remainingUnseen = state.filtered.filter((item) => !isSeenOrInteracted(item)).length;
      summaryEl.textContent =
        `${remainingUnseen} not seen (${totalVisible} total)${updated}`;
    } else {
      summaryEl.textContent =
        `${state.filtered.length} apartment${state.filtered.length === 1 ? "" : "s"}${updated}`;
    }
  }
}

function stripUnitFromStreet(raw) {
  let s = String(raw || "").trim();
  if (!s) return "";
  s = s.replace(/\s*,\s*.*$/, "").trim();
  s = s.replace(/\s*(?:#\s*[a-z0-9][a-z0-9\-/.]*|\b(?:unit|apt|apartment|suite|ste)\s*\.?\s*#?\s*[a-z0-9][a-z0-9\-/.]*)\s*$/i, "");
  return s.replace(/[,.\s]+$/, "").trim();
}

function canonicalBuildingKeyFromItem(item) {
  if (!item) return "";
  if (typeof item.building_key === "string" && item.building_key.trim()) {
    const cleanedKey = item.building_key
      .trim()
      .replace(/^addr:\s*/i, "")
      .trim()
      .toLowerCase()
      .replace(/\s+/g, " ");
    if (cleanedKey) return cleanedKey;
  }
  const dk = String(item.dedup_key || item.id || "").trim();
  let candidate = "";
  if (dk.toLowerCase().startsWith("addr:")) {
    candidate = dk.slice(5).trim();
  } else if (item.address) {
    candidate = shortAddress(item.address);
  }
  if (candidate) {
    const stripped = stripUnitFromStreet(candidate).toLowerCase().replace(/\s+/g, " ");
    const hasStreetNumAndName =
      /^\d+[a-z]?(?:-\d+[a-z]?)?\s+[a-z0-9]/i.test(stripped) &&
      !/^\d+(?:st|nd|rd|th)\b/i.test(stripped) &&
      !/\s(?:&|near|at)\s/i.test(stripped);
    if (hasStreetNumAndName) {
      return stripped;
    }
  }
  return dk.toLowerCase();
}

function normalizedBedBucket(beds) {
  if (beds === null || beds === undefined) return "?";
  const s = String(beds).trim().toLowerCase();
  if (!s) return "?";
  const rangeMatch = s.match(/^(\d+)\s*[-–—,\/]\s*(\d+)/);
  if (rangeMatch) return `${rangeMatch[1]}-${rangeMatch[2]}`;
  const numMatch = s.match(/^(\d+(?:\.\d+)?)(?:\s*(?:bd|br|bed|beds|bedroom|bedrooms))?$/);
  if (numMatch) {
    const n = Number(numMatch[1]);
    if (Number.isFinite(n)) return String(n);
  }
  return s;
}

function displayBuildingName(item, fallbackKey) {
  if (item && item.address) {
    const cleaned = stripUnitFromStreet(shortAddress(item.address));
    if (cleaned) return cleaned;
  }
  return shortAddress(item?.address) || item?.title || fallbackKey || "Building";
}

function extractUnitLabel(item) {
  const addr = shortAddress(item?.address || "");
  if (addr) {
    const m = addr.match(/(#\s*[a-z0-9][a-z0-9\-/.]*|\b(?:unit|apt|apartment|suite|ste)\s*\.?\s*#?\s*[a-z0-9][a-z0-9\-/.]*)\s*$/i);
    if (m) return m[1].replace(/\s+/g, " ").trim();
  }
  return addr || item?.title || "Unit";
}

function buildListingGroups(filteredItems) {
  const groups = [];
  const groupsByKey = new Map();
  const groupKeyByItemId = new Map();

  // Never hide saved units behind a collapse toggle when viewing Saved
  if (state.savedOnly) {
    for (let i = 0; i < filteredItems.length; i += 1) {
      const item = filteredItems[i];
      const key = `solo::${item.id}`;
      const group = {
        key,
        buildingKey: canonicalBuildingKeyFromItem(item),
        bedBucket: normalizedBedBucket(item.beds),
        displayName: displayBuildingName(item, ""),
        items: [item],
      };
      groups.push(group);
      groupsByKey.set(key, group);
      groupKeyByItemId.set(item.id, key);
    }
    state.groups = groups;
    state.groupsByKey = groupsByKey;
    state.groupKeyByItemId = groupKeyByItemId;
    return groups;
  }

  for (let i = 0; i < filteredItems.length; i += 1) {
    const item = filteredItems[i];
    const bKey = canonicalBuildingKeyFromItem(item);
    const bedBucket = normalizedBedBucket(item.beds);
    const key = bKey || `solo::${item.id}`;
    let group = groupsByKey.get(key);
    if (!group) {
      group = {
        key,
        buildingKey: bKey,
        bedBucket,
        displayName: displayBuildingName(item, bKey),
        items: [],
      };
      groups.push(group);
      groupsByKey.set(key, group);
    }
    group.items.push(item);
    groupKeyByItemId.set(item.id, key);
  }

  state.groups = groups;
  state.groupsByKey = groupsByKey;
  state.groupKeyByItemId = groupKeyByItemId;
  return groups;
}

function shouldAutoExpandGroup(group) {
  if (!group || group.items.length <= 1) return false;
  if (state.savedOnly) return true;
  const q = state.search.trim().toLowerCase();
  if (q) {
    const bKey = group.buildingKey || "";
    const repHood = String(group.items[0]?.neighborhood || "").toLowerCase();
    if (!bKey.includes(q) && !repHood.includes(q)) return true;
  }
  for (let i = 1; i < group.items.length; i += 1) {
    if (isSaved(group.items[i]) || hasComment(group.items[i])) return true;
  }
  return false;
}

function isGroupExpanded(group) {
  if (!group || group.items.length <= 1) return false;
  if (state.savedOnly) return true;
  if (state.expandedGroups.has(group.key)) return true;
  if (state.collapsedGroups.has(group.key)) return false;
  return shouldAutoExpandGroup(group);
}

function formatSiblingToggleText(group, expanded) {
  const extraCount = group.items.length - 1;
  const bedNums = Array.from(
    new Set(
      group.items
        .map((x) => normalizedBedBucket(x.beds))
        .filter((b) => b && b !== "?")
    )
  ).sort((a, b) => Number(a) - Number(b));
  const sameBedPart = bedNums.length === 1 ? `${bedNums[0]} bd ` : "";
  const mixedBedPart = bedNums.length > 1 ? `${bedNums[0]}-${bedNums[bedNums.length - 1]} bd, ` : "";
  const unitWord = extraCount === 1 ? "unit" : "units";
  const bldgLabel = group.displayName;
  const prices = group.items
    .map((x) => Number(x.price))
    .filter((n) => Number.isFinite(n) && n > 0);
  let rangePart = "";
  if (prices.length > 0) {
    const minP = Math.min(...prices);
    const maxP = Math.max(...prices);
    const priceStr = minP === maxP ? fmtPrice(minP) : `${fmtPrice(minP)}-${fmtPrice(maxP)}`;
    rangePart = ` (${mixedBedPart}${priceStr})`;
  } else if (mixedBedPart) {
    rangePart = ` (${mixedBedPart.replace(/,\s*$/, "")})`;
  }
  const prefix = expanded ? "Hide" : "+";
  return `${prefix} ${extraCount} more ${sameBedPart}${unitWord} at ${bldgLabel}${rangePart}`;
}

function renderPrimaryCardHtml(item, cardIdx) {
  const id = item.id;
  const photos = getPhotos(item);
  const preferredIdx = photos.length ? (state.photoIdx.get(id) || 0) % photos.length : 0;
  const curIdx = findNextWorkingPhotoIdx(item, preferredIdx, 1);
  if (curIdx >= 0) state.photoIdx.set(id, curIdx);

  const itemSaved = isSaved(item);
  const itemHidden = isHidden(item);
  const validLinks = dedupListingLinks(item.urls);
  const primaryLink = validLinks[0] || null;
  const extraLinks = validLinks.slice(1, 3);
  const dropAmt = Number(item.price_drop_amount);
  const hasPriceDrop = isPriceDrop(item);
  const dropPillHtml = hasPriceDrop
    ? `<span class="price-drop-pill">${Number.isFinite(dropAmt) && dropAmt > 0 ? `-$${dropAmt.toLocaleString()}` : "Price drop"}</span>`
    : "";

  const hasBeds = item.beds !== null && item.beds !== undefined && item.beds !== "";
  const sqftNum = Number(item.sqft);
  const specs = [
    hasBeds ? `${esc(item.beds)} bd` : null,
    item.baths ? `${esc(item.baths)} ba` : null,
    Number.isFinite(sqftNum) && sqftNum > 0 ? `${sqftNum.toLocaleString()} sf` : null,
  ]
    .filter(Boolean)
    .join(" · ");

  const loadingAttr = cardIdx < 8 ? 'loading="eager"' : 'loading="lazy"';
  const priorityAttr = cardIdx < 4 ? ' fetchpriority="high"' : "";
  const photoHtml =
    curIdx >= 0
      ? `<img src="${esc(photos[curIdx])}" alt="${esc(shortAddress(item.address))}" ${loadingAttr}${priorityAttr} decoding="async" referrerpolicy="no-referrer" data-card-img="1" data-img-id="${esc(id)}" data-img-idx="${curIdx}" />
         <div class="photo-empty hidden">Photo unavailable</div>`
      : `<div class="photo-empty">${photos.length ? "Photo unavailable" : "No photos"}</div>`;

  const failed = state.failedPhotos.get(id);
  const workingIndices = [];
  for (let i = 0; i < photos.length; i += 1) {
    if (!failed || !failed.has(i)) workingIndices.push(i);
  }
  const workingCount = workingIndices.length;
  const dotsHtml =
    curIdx >= 0 && workingCount > 1
      ? `<button type="button" class="photo-arrow photo-prev" data-action="prev" data-id="${esc(id)}" aria-label="Previous photo">&#8249;</button>
         <button type="button" class="photo-arrow photo-next" data-action="next" data-id="${esc(id)}" aria-label="Next photo">&#8250;</button>
         <div class="photo-dots${workingCount > 14 ? " is-dense" : ""}">${workingIndices.map((photoI) => `<span class="photo-dot ${photoI === curIdx ? "active" : ""}" data-photo-idx="${photoI}"></span>`).join("")}</div>`
      : "";

  const note = conciseCardNote(item);
  const userComment = getCommentText(item);
  const userCommentHtml = userComment
    ? `<div class="card-user-note" title="${esc(userComment)}">${esc(userComment)}</div>`
    : "";
  const linksHtml = primaryLink || extraLinks.length
    ? `<div class="card-links">
         ${primaryLink ? `<a class="card-ext-link" href="${esc(safeHref(primaryLink.url))}" target="_blank" rel="noopener noreferrer" data-stop="1">${esc(primaryLink.label)} &#8599;</a>` : ""}
         ${extraLinks.map((u) => `<a class="card-ext-chip" href="${esc(safeHref(u.url))}" target="_blank" rel="noopener noreferrer" data-stop="1">${esc(u.label)} &#8599;</a>`).join("")}
       </div>`
    : "";

  return `
      <article class="card ${state.activeId === id ? "is-selected" : ""} ${itemHidden ? "is-hidden-item" : ""} ${isViewed(item) ? "is-viewed" : ""}" data-id="${esc(id)}" tabindex="0">
        <div class="photo-frame">
          ${photoHtml}
          ${dotsHtml}
          <div class="card-tools">
            <button type="button" class="tool-icon ${itemSaved ? "is-saved" : ""}" data-action="save" data-id="${esc(id)}" aria-pressed="${itemSaved}" aria-label="${itemSaved ? "Unsave" : "Save"}" title="${itemSaved ? "Unsave" : "Save"}">${itemSaved ? "&#9733;" : "&#9734;"}</button>
            <button type="button" class="tool-icon" data-action="hide" data-id="${esc(id)}" aria-pressed="${itemHidden}" aria-label="${itemHidden ? "Restore" : "Hide"}" title="${itemHidden ? "Restore" : "Hide"}">&times;</button>
          </div>
        </div>
        <div class="card-info">
          <div class="card-line-1">
            <span class="card-price-group">
              <span class="card-price">${fmtPrice(item.price)}</span>
              ${dropPillHtml}
            </span>
            <span class="card-specs">${specs}</span>
          </div>
          <div class="card-line-2">
            ${esc(shortAddress(item.address) || item.title)} <span class="card-hood">· ${esc(item.neighborhood || "SF")}</span>
          </div>
          <div class="card-line-3">
            <span class="card-note">${esc(note)}</span>
            ${linksHtml}
          </div>
          ${userCommentHtml}
        </div>
      </article>
    `;
}

function renderSiblingCardHtml(item) {
  const id = item.id;
  const itemSaved = isSaved(item);
  const itemHidden = isHidden(item);
  const validLinks = dedupListingLinks(item.urls);
  const primaryLink = validLinks[0] || null;
  const hasBeds = item.beds !== null && item.beds !== undefined && item.beds !== "";
  const sqftNum = Number(item.sqft);
  const specs = [
    extractUnitLabel(item),
    hasBeds ? `${item.beds} bd` : null,
    item.baths ? `${item.baths} ba` : null,
    Number.isFinite(sqftNum) && sqftNum > 0 ? `${sqftNum.toLocaleString()} sf` : null,
  ]
    .filter(Boolean)
    .join(" · ");
  const note = conciseCardNote(item);
  const userComment = getCommentText(item);
  const userCommentHtml = userComment
    ? `<div class="card-user-note" title="${esc(userComment)}">${esc(userComment)}</div>`
    : "";
  return `
      <article class="card card-sibling ${state.activeId === id ? "is-selected" : ""} ${itemHidden ? "is-hidden-item" : ""} ${isViewed(item) ? "is-viewed" : ""}" data-id="${esc(id)}" tabindex="0">
        <div class="sibling-row-top">
          <div class="sibling-main">
            <span class="sibling-price">${fmtPrice(item.price)}</span>
            <span class="sibling-specs">${esc(specs)}</span>
          </div>
          <div class="sibling-tools">
            <button type="button" class="sibling-tool-btn ${itemSaved ? "is-saved" : ""}" data-action="save" data-id="${esc(id)}" aria-pressed="${itemSaved}" aria-label="${itemSaved ? "Unsave" : "Save"}" title="${itemSaved ? "Unsave" : "Save"}">${itemSaved ? "&#9733;" : "&#9734;"}</button>
            <button type="button" class="sibling-tool-btn" data-action="hide" data-id="${esc(id)}" aria-pressed="${itemHidden}" aria-label="${itemHidden ? "Restore" : "Hide"}" title="${itemHidden ? "Restore" : "Hide"}">&times;</button>
          </div>
        </div>
        ${
          note || primaryLink
            ? `<div class="sibling-row-bottom">
                 <span class="card-note">${esc(note)}</span>
                 ${primaryLink ? `<a class="card-ext-link" href="${esc(safeHref(primaryLink.url))}" target="_blank" rel="noopener noreferrer" data-stop="1">${esc(primaryLink.label)} &#8599;</a>` : ""}
               </div>`
            : ""
        }
        ${userCommentHtml}
      </article>
    `;
}

function renderGroupHtml(group, groupIdx) {
  if (group.items.length <= 1) {
    return renderPrimaryCardHtml(group.items[0], groupIdx);
  }
  const expanded = isGroupExpanded(group);
  const toggleText = formatSiblingToggleText(group, expanded);
  const chevron = expanded ? "&#9652;" : "&#9662;";
  const siblingsHtml = expanded
    ? `<div class="sibling-cards">${group.items.slice(1).map((sib) => renderSiblingCardHtml(sib)).join("")}</div>`
    : "";
  return `
      <div class="card-group" data-group-key="${esc(group.key)}" data-expanded="${expanded}">
        ${renderPrimaryCardHtml(group.items[0], groupIdx)}
        <button type="button" class="sibling-toggle" data-action="toggle-group" data-group-key="${esc(group.key)}" aria-expanded="${expanded}">
          <span class="sibling-toggle-label">${esc(toggleText)}</span>
          <span class="sibling-toggle-chevron" aria-hidden="true">${chevron}</span>
        </button>
        ${siblingsHtml}
      </div>
    `;
}

function patchCardElementInPlace(card, item) {
  const id = item.id;
  const isSel = state.activeId === id;
  const itemSaved = isSaved(item);
  const itemHidden = isHidden(item);
  const itemViewed = isViewed(item);
  card.classList.toggle("is-selected", isSel);
  card.classList.toggle("is-hidden-item", itemHidden);
  card.classList.toggle("is-viewed", itemViewed);
  if (isSel) activeCardEl = card;

  const saveBtn = card.querySelector('button[data-action="save"]');
  if (saveBtn) {
    saveBtn.classList.toggle("is-saved", itemSaved);
    saveBtn.setAttribute("aria-pressed", String(itemSaved));
    const saveLabel = itemSaved ? "Unsave" : "Save";
    saveBtn.setAttribute("aria-label", saveLabel);
    saveBtn.title = saveLabel;
    const starChar = itemSaved ? "\u2605" : "\u2606";
    if (saveBtn.textContent !== starChar) saveBtn.textContent = starChar;
  }
  const hideBtn = card.querySelector('button[data-action="hide"]');
  if (hideBtn) {
    hideBtn.setAttribute("aria-pressed", String(itemHidden));
    const hideLabel = itemHidden ? "Restore" : "Hide";
    hideBtn.setAttribute("aria-label", hideLabel);
    hideBtn.title = hideLabel;
  }

  const userComment = getCommentText(item);
  const noteHost = card.classList.contains("card-sibling") ? card : card.querySelector(".card-info");
  if (noteHost) {
    let noteEl = noteHost.querySelector(":scope > .card-user-note");
    if (userComment) {
      if (!noteEl) {
        noteEl = document.createElement("div");
        noteEl.className = "card-user-note";
        noteHost.appendChild(noteEl);
      }
      if (noteEl.textContent !== userComment) noteEl.textContent = userComment;
      if (noteEl.title !== userComment) noteEl.title = userComment;
    } else if (noteEl) {
      noteEl.remove();
    }
  }

  if (card.classList.contains("card-sibling")) return;

  const photos = getPhotos(item);
  const preferredIdx = photos.length ? (state.photoIdx.get(id) || 0) % photos.length : 0;
  const curIdx = findNextWorkingPhotoIdx(item, preferredIdx, 1);
  if (curIdx >= 0) state.photoIdx.set(id, curIdx);
  const img = card.querySelector(".photo-frame img[data-card-img]");
  if (img) {
    if (curIdx >= 0) {
      if (img.dataset.imgIdx !== String(curIdx)) {
        img.dataset.imgIdx = String(curIdx);
        img.src = photos[curIdx];
      }
      if (img.style.display === "none") img.style.display = "block";
      const altText = shortAddress(item.address);
      if (img.alt !== altText) img.alt = altText;
      const fb = card.querySelector(".photo-empty");
      if (fb) fb.classList.add("hidden");
    } else {
      img.style.display = "none";
      const fb = card.querySelector(".photo-empty");
      if (fb) fb.classList.remove("hidden");
    }
  }
  const dotsWrap = card.querySelector(".photo-dots");
  if (dotsWrap) {
    const failed = state.failedPhotos.get(id);
    let workingCount = 0;
    for (let i = 0; i < photos.length; i += 1) {
      if (!failed || !failed.has(i)) workingCount += 1;
    }
    dotsWrap.querySelectorAll(".photo-dot").forEach((d) => {
      const pi = Number(d.dataset.photoIdx);
      const isFailed = Boolean(failed && failed.has(pi));
      d.classList.toggle("hidden", isFailed);
      d.classList.toggle("active", !isFailed && pi === curIdx);
    });
    dotsWrap.classList.toggle("is-dense", workingCount > 14);
    const hideMulti = curIdx < 0 || workingCount <= 1;
    card.querySelectorAll(".photo-arrow, .photo-dots").forEach((el) => el.classList.toggle("hidden", hideMulti));
  }
}

function updateGroupElementInPlace(groupKey) {
  const group = state.groupsByKey.get(groupKey);
  const grid = document.getElementById("cards-grid");
  if (!group || !grid || group.items.length <= 1) return false;
  const groupEl = grid.querySelector(`.card-group[data-group-key="${CSS.escape(groupKey)}"]`);
  if (!groupEl) return false;

  const feedVisible = isFeedPaneVisible();
  const expanded = isGroupExpanded(group);
  groupEl.dataset.expanded = String(expanded);
  const toggleBtn = groupEl.querySelector('button.sibling-toggle[data-action="toggle-group"]');
  if (toggleBtn) {
    toggleBtn.setAttribute("aria-expanded", String(expanded));
    const labelEl = toggleBtn.querySelector(".sibling-toggle-label");
    if (labelEl) labelEl.textContent = formatSiblingToggleText(group, expanded);
    const chevEl = toggleBtn.querySelector(".sibling-toggle-chevron");
    if (chevEl) chevEl.innerHTML = expanded ? "&#9652;" : "&#9662;";
  }
  const existingSibs = groupEl.querySelector(".sibling-cards");
  if (expanded) {
    const sibHtml = group.items.slice(1).map((sib) => renderSiblingCardHtml(sib)).join("");
    if (existingSibs) {
      existingSibs.innerHTML = sibHtml;
    } else {
      const wrap = document.createElement("div");
      wrap.className = "sibling-cards";
      wrap.innerHTML = sibHtml;
      groupEl.appendChild(wrap);
    }
  } else if (existingSibs) {
    if (activeCardEl && existingSibs.contains(activeCardEl)) {
      activeCardEl = null;
    }
    existingSibs.remove();
  }
  if (state.activeId) {
    activeCardEl = grid.querySelector(`.card[data-id="${CSS.escape(state.activeId)}"]`);
  }
  if (feedVisible) {
    syncScrollSeenObserver(true);
  }
  return true;
}

function toggleGroup(groupKey) {
  if (!groupKey) return;
  const group = state.groupsByKey.get(groupKey);
  if (!group || group.items.length <= 1) return;
  const currentlyExpanded = isGroupExpanded(group);
  if (currentlyExpanded) {
    state.expandedGroups.delete(groupKey);
    state.collapsedGroups.add(groupKey);
  } else {
    state.collapsedGroups.delete(groupKey);
    state.expandedGroups.add(groupKey);
  }
  if (!updateGroupElementInPlace(groupKey)) {
    renderCards(true);
  }
}

function renderCards(forceRebuild = false) {
  const grid = document.getElementById("cards-grid");
  const empty = document.getElementById("empty-state");
  if (!grid || !empty) return;
  activeCardEl = null;

  if (!state.filtered.length) {
    state.groups = [];
    state.groupsByKey.clear();
    state.groupKeyByItemId.clear();
    disconnectScrollSeenObserver();
    grid.innerHTML = "";
    const emptyTitle = empty.querySelector(".empty-title");
    const emptyBtn = document.getElementById("empty-reset-btn");
    if (emptyTitle && emptyBtn) {
      const bounds = state.filterByMap ? captureValidMapBounds() : null;
      const showHidden = state.flags.has("show_dismissed");
      const matchingWithoutScanFilters = (state.newOnly || state.unseenOnly) && !state.savedOnly
        ? state.listings.filter((item) =>
            itemMatchesFilters(item, { bounds, showHidden, ignoreNewOnly: true, ignoreUnseenOnly: true })
          ).length
        : 0;
      if ((state.newOnly || state.unseenOnly) && !state.savedOnly && matchingWithoutScanFilters > 0) {
        emptyBtn.dataset.mode = "clear-scan-filters";
        if (state.newOnly && !state.unseenOnly) {
          emptyTitle.textContent = "No new apartments match from the last scan.";
        } else if (state.unseenOnly && !state.newOnly) {
          emptyTitle.textContent = "You've seen all matching apartments.";
        } else {
          emptyTitle.textContent = "No unseen new apartments match these filters.";
        }
        emptyBtn.textContent = `Show all ${matchingWithoutScanFilters} apartment${matchingWithoutScanFilters === 1 ? "" : "s"}`;
      } else {
        emptyBtn.dataset.mode = "reset-all";
        emptyTitle.textContent = "No apartments match these filters.";
        emptyBtn.textContent = "Reset filters";
      }
    }
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");

  const groups = buildListingGroups(state.filtered);

  if (!forceRebuild) {
    const existingChildren = grid.children;
    let canPatchInPlace = existingChildren.length === groups.length;
    if (canPatchInPlace) {
      for (let idx = 0; idx < groups.length; idx += 1) {
        const el = existingChildren[idx];
        const group = groups[idx];
        if (group.items.length === 1) {
          if (!el || !el.classList.contains("card") || el.dataset.id !== group.items[0].id) {
            canPatchInPlace = false;
            break;
          }
        } else {
          const expanded = isGroupExpanded(group);
          if (
            !el ||
            !el.classList.contains("card-group") ||
            el.dataset.groupKey !== group.key ||
            el.dataset.expanded !== String(expanded)
          ) {
            canPatchInPlace = false;
            break;
          }
          const repEl = el.querySelector(":scope > .card");
          if (!repEl || repEl.dataset.id !== group.items[0].id) {
            canPatchInPlace = false;
            break;
          }
          if (expanded) {
            const sibEls = el.querySelectorAll(":scope > .sibling-cards > .card-sibling");
            if (sibEls.length !== group.items.length - 1) {
              canPatchInPlace = false;
              break;
            }
            for (let s = 1; s < group.items.length; s += 1) {
              if (sibEls[s - 1].dataset.id !== group.items[s].id) {
                canPatchInPlace = false;
                break;
              }
            }
            if (!canPatchInPlace) break;
          }
        }
      }
    }
    if (canPatchInPlace) {
      for (let idx = 0; idx < groups.length; idx += 1) {
        const el = existingChildren[idx];
        const group = groups[idx];
        if (group.items.length === 1) {
          patchCardElementInPlace(el, group.items[0]);
        } else {
          const repEl = el.querySelector(":scope > .card");
          if (repEl) patchCardElementInPlace(repEl, group.items[0]);
          const expanded = isGroupExpanded(group);
          const labelEl = el.querySelector(".sibling-toggle-label");
          if (labelEl) {
            const nextLabel = formatSiblingToggleText(group, expanded);
            if (labelEl.textContent !== nextLabel) labelEl.textContent = nextLabel;
          }
          if (expanded) {
            const sibEls = el.querySelectorAll(":scope > .sibling-cards > .card-sibling");
            for (let s = 1; s < group.items.length; s += 1) {
              patchCardElementInPlace(sibEls[s - 1], group.items[s]);
            }
          }
        }
      }
      if (!scrollSeenObserver && isFeedPaneVisible()) {
        syncScrollSeenObserver();
      }
      return;
    }
  }

  const htmlParts = new Array(groups.length);
  for (let idx = 0; idx < groups.length; idx += 1) {
    htmlParts[idx] = renderGroupHtml(groups[idx], idx);
  }

  const feedVisible = isFeedPaneVisible();
  grid.innerHTML = htmlParts.join("");
  if (state.activeId) {
    activeCardEl = grid.querySelector(`.card[data-id="${CSS.escape(state.activeId)}"]`);
  }
  syncScrollSeenObserver(feedVisible);
}

function renderMarkers(refit = false) {
  if (!map || !markersLayer) return;

  const mappable = [];
  for (let i = 0; i < state.filtered.length; i += 1) {
    const item = state.filtered[i];
    if (!item.lat || !item.lng) continue;
    const lat = Number(item.lat);
    const lng = Number(item.lng);
    if (!Number.isFinite(lat) || !Number.isFinite(lng)) continue;
    mappable.push({ item, lat, lng });
  }

  let canPatchInPlace = !refit && markersById.size > 0 && mappable.length === markersById.size;
  if (canPatchInPlace) {
    for (let i = 0; i < mappable.length; i += 1) {
      if (!markersById.has(mappable[i].item.id)) {
        canPatchInPlace = false;
        break;
      }
    }
  }
  if (canPatchInPlace) {
    const changedClustered = [];
    for (let i = 0; i < mappable.length; i += 1) {
      const { item } = mappable[i];
      const entry = markersById.get(item.id);
      entry.item = item;
      const marker = entry.marker;
      const tierNum = getTierNum(item);
      const isTier1 = tierNum === 1;
      const itemSaved = isSaved(item);
      const itemViewed = isViewed(item);
      const isActive = state.activeId === item.id;
      const prevSaved = Boolean(marker.options._isSaved);
      const prevViewed = Boolean(marker.options._isViewed);
      const prevTier = marker.options._tierNum;

      marker.options._isTier1 = isTier1;
      marker.options._tierNum = tierNum;
      marker.options._isSaved = itemSaved;
      marker.options._isViewed = itemViewed;

      syncMarkerPinHtml(entry, isActive);

      const zOffset = isActive ? 1000 : itemSaved ? 300 : itemViewed ? 10 : isTier1 ? 200 : tierNum === 2 ? 60 : tierNum === 3 ? 40 : 20;
      marker.setZIndexOffset(zOffset);

      const pinEl = marker.getElement()?.querySelector(".sf-pin");
      if (pinEl) {
        pinEl.classList.toggle("tier-1", tierNum === 1);
        pinEl.classList.toggle("tier-2", tierNum === 2);
        pinEl.classList.toggle("tier-3", tierNum === 3);
        pinEl.classList.toggle("tier-4", tierNum === 4);
        pinEl.classList.toggle("is-saved", itemSaved);
        pinEl.classList.toggle("is-viewed", itemViewed);
        pinEl.classList.toggle("is-active", isActive);
      }
      if (prevSaved !== itemSaved || prevViewed !== itemViewed || prevTier !== tierNum) {
        changedClustered.push(marker);
      }
    }
    if (changedClustered.length > 0 && typeof markersLayer.refreshClusters === "function") {
      markersLayer.refreshClusters(changedClustered);
    }
    syncActivePin();
    return;
  }

  markersLayer.clearLayers();
  markersById.clear();
  activeClusterEl = null;

  const coords = [];
  const used = new Map();
  const batch = [];

  mappable.forEach(({ item, lat: rawLat, lng: rawLng }) => {
    let lat = rawLat;
    let lng = rawLng;

    // Separate co-located / same-building units so they cluster cleanly at <=19 and fan out without overlap at zoom 20
    const cell = `${Math.round(lat / 0.00025)},${Math.round(lng / 0.00025)}`;
    const count = used.get(cell) || 0;
    if (count > 0) {
      if (count <= 6) {
        const angle = (count - 1) * (Math.PI / 3);
        lat += Math.cos(angle) * 0.00012;
        lng += Math.sin(angle) * 0.00012;
      } else {
        const angle = (count - 7) * 2.4;
        lat += Math.cos(angle) * 0.00023;
        lng += Math.sin(angle) * 0.00023;
      }
    }
    used.set(cell, count + 1);
    coords.push([lat, lng]);

    const tierNum = getTierNum(item);
    const isTier1 = tierNum === 1;
    const itemSaved = isSaved(item);
    const itemViewed = isViewed(item);

    const icon = L.divIcon({
      className: "sf-pin-wrap",
      html: buildMarkerPinHtml(item, state.activeId === item.id),
      iconSize: [54, 26],
      iconAnchor: [27, 13],
    });

    const marker = L.marker([lat, lng], {
      icon,
      zIndexOffset: state.activeId === item.id ? 1000 : itemSaved ? 300 : itemViewed ? 10 : isTier1 ? 200 : tierNum === 2 ? 60 : tierNum === 3 ? 40 : 20,
      _isTier1: isTier1,
      _tierNum: tierNum,
      _isSaved: itemSaved,
      _isViewed: itemViewed,
    });

    // Guard popup autoPan BEFORE bindPopup registers its click listener so Search this area never clears the popup
    marker.on("preclick", () => {
      if (state.filterByMap) armMapFilterSuppression(700, "once");
    });
    // Never call setIcon() inside click handler - toggle class in place so popup stays open
    marker.on("click", () => {
      if (state.filterByMap) armMapFilterSuppression(700, "once");
      markViewed(item.id);
      highlightListing(item.id, true);
    });

    marker.bindPopup(() => buildMarkerPopupHtml(item), {
      closeButton: true,
      maxWidth: 250,
      autoPanPaddingTopLeft: [56, 68],
      autoPanPaddingBottomRight: [20, 20],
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
    if (isMapVisible()) {
      pendingMapRefit = false;
      map.fitBounds(coords, { padding: [36, 36], maxZoom: 15, animate: false });
      captureValidMapBounds();
    } else {
      pendingMapRefit = true;
    }
  }
  syncActivePin();
}

function buildMarkerPopupHtml(item) {
  const photos = getPhotos(item);
  const firstPhotoIdx = findNextWorkingPhotoIdx(item, state.photoIdx.get(item.id) || 0, 1);
  const img = firstPhotoIdx >= 0 ? photos[firstPhotoIdx] : "";
  const validLinks = dedupListingLinks(item.urls);
  const link = validLinks[0] || null;
  const popupBeds = item.beds !== null && item.beds !== undefined && item.beds !== "" ? item.beds : "?";
  return `
      <div class="popup-box" data-open-drawer="${esc(item.id)}">
        ${img ? `<img src="${esc(img)}" referrerpolicy="no-referrer" decoding="async" alt="" data-popup-img="1" data-img-id="${esc(item.id)}" data-img-idx="${firstPhotoIdx}" />` : ""}
        <div class="popup-text">
          <div class="popup-price">${fmtPrice(item.price)} · ${esc(popupBeds)} bd</div>
          <div class="popup-addr">${esc(shortAddress(item.address) || item.title)}</div>
          <div class="popup-links">
            <button type="button" data-open-drawer="${esc(item.id)}">Photos &amp; notes</button>
            ${link ? `<a href="${esc(safeHref(link.url))}" target="_blank" rel="noopener noreferrer">${esc(link.label)} &#8599;</a>` : ""}
          </div>
        </div>
      </div>
    `;
}

function showMapBeacon(id) {
  if (!beaconLayer) return;
  beaconLayer.clearLayers();
  beaconMarker = null;
  if (!id) return;
  const entry = markersById.get(id);
  let ll = null;
  let item = null;
  if (entry) {
    item = entry.item;
    const rawLat = Number(item?.lat);
    const rawLng = Number(item?.lng);
    ll = item?.lat && item?.lng && Number.isFinite(rawLat) && Number.isFinite(rawLng)
      ? [rawLat, rawLng]
      : entry.marker.getLatLng();
  } else if (id === state.drawerId) {
    const listing = state.listingById.get(id);
    if (listing && listing.lat && listing.lng) {
      const lat = Number(listing.lat);
      const lng = Number(listing.lng);
      if (Number.isFinite(lat) && Number.isFinite(lng)) {
        ll = [lat, lng];
        item = listing;
      }
    }
  }
  if (!ll || !item) return;
  const icon = L.divIcon({
    className: "sf-beacon-wrap",
    html: `<div class="sf-beacon">${fmtPinPrice(item.price)}</div>`,
    iconSize: [0, 0],
    iconAnchor: [0, 0],
  });
  beaconMarker = L.marker(ll, {
    icon,
    interactive: false,
    keyboard: false,
    zIndexOffset: 2500,
  });
  beaconMarker.addTo(beaconLayer);
}

function buildMarkerPinHtml(item, isActive = false) {
  const tierCls = getTierClass(item);
  const savedCls = isSaved(item) ? "is-saved" : "";
  const viewedCls = isViewed(item) ? "is-viewed" : "";
  const activeCls = isActive ? "is-active" : "";
  return `<div class="sf-pin ${tierCls} ${savedCls} ${viewedCls} ${activeCls}">${fmtPinPrice(item.price)}</div>`;
}

function syncMarkerPinHtml(entry, isActive = false) {
  if (!entry || !entry.marker || !entry.item) return;
  if (entry.marker.options && entry.marker.options.icon && entry.marker.options.icon.options) {
    entry.marker.options.icon.options.html = buildMarkerPinHtml(entry.item, isActive);
  }
}

function syncActivePin() {
  if (activeClusterEl) {
    activeClusterEl.classList.remove("is-active");
    activeClusterEl = null;
  }
  let targetId = state.activeId && markersById.has(state.activeId) ? state.activeId : null;
  if (!targetId && state.drawerId) {
    targetId = state.drawerId;
  }
  if (!targetId) {
    showMapBeacon(null);
    return;
  }

  // Always show crisp unclustered beacon at exact street coordinates so user sees location even inside clusters
  showMapBeacon(targetId);

  const entry = markersById.get(targetId);
  if (!entry) return;
  syncMarkerPinHtml(entry, true);
  entry.marker.setZIndexOffset(1000);
  const pinEl = entry.marker.getElement()?.querySelector(".sf-pin");
  if (pinEl) {
    pinEl.classList.add("is-active");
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

function isFeedPaneVisible() {
  if (state.view === "map") return false;
  const feedPane = document.querySelector(".feed-pane");
  const grid = document.getElementById("cards-grid");
  if (!feedPane || !grid) return false;
  return feedPane.offsetWidth > 0 && feedPane.offsetHeight > 0 && grid.offsetWidth > 0;
}

function isSingleColumnFeed() {
  if (!isFeedPaneVisible()) return false;
  const grid = document.getElementById("cards-grid");
  const cols = getComputedStyle(grid).gridTemplateColumns.trim();
  if (!cols || cols === "none") return false;
  const tracks = cols.replace(/\([^)]*\)/g, "x").split(/\s+/).filter(Boolean);
  return tracks.length === 1;
}

function disconnectScrollSeenObserver() {
  if (scrollSeenObserver) {
    scrollSeenObserver.disconnect();
    scrollSeenObserver = null;
  }
  scrollSeenVisibleIds.clear();
}

function suppressScrollSeenBriefly(ms = 400) {
  scrollSeenSuppressed = true;
  clearTimeout(scrollSeenSuppressTimer);
  scrollSeenSuppressTimer = setTimeout(() => {
    scrollSeenSuppressed = false;
    const feedPane = document.querySelector(".feed-pane");
    scrollSeenLastTop = feedPane ? feedPane.scrollTop : 0;
    lastScrollDownAt = 0;
  }, ms);
}

function markCardAndCollapsedSiblingsScrolledSeen(cardEl, id) {
  const markOne = (targetId) => {
    if (!targetId) return;
    const item = state.listingById.get(targetId);
    if (item && !isSeenOrInteracted(item)) {
      state.sessionScrollSeenIds.add(targetId);
      markViewed(targetId);
    }
  };
  markOne(id);
  const groupEl = cardEl && typeof cardEl.closest === "function" ? cardEl.closest(".card-group") : null;
  if (groupEl && groupEl.dataset.expanded === "false") {
    const gKey = groupEl.dataset.groupKey;
    const group = gKey && state.groupsByKey ? state.groupsByKey.get(gKey) : null;
    if (group && Array.isArray(group.items) && group.items.length > 1) {
      for (let j = 1; j < group.items.length; j += 1) {
        markOne(group.items[j].id);
      }
    }
  }
}

function markScrolledPastCardsInFeed() {
  if (scrollSeenSuppressed || !isFeedPaneVisible()) return;
  const feedPane = document.querySelector(".feed-pane");
  const grid = document.getElementById("cards-grid");
  if (!feedPane || !grid || feedPane.scrollTop <= 0) return;
  const now = performance.now();
  if (lastScrollDownAt <= 0 || now - lastScrollDownAt > 1500) return;
  const rootTop = feedPane.getBoundingClientRect().top;
  const cards = grid.querySelectorAll(".card[data-id]");
  for (let i = 0; i < cards.length; i += 1) {
    const card = cards[i];
    const id = card.dataset.id;
    if (!id) continue;
    const rect = card.getBoundingClientRect();
    if (!rect || rect.height <= 0 || rect.width <= 0) continue;
    if (rect.bottom <= rootTop + 12) {
      scrollSeenVisibleIds.delete(id);
      markCardAndCollapsedSiblingsScrolledSeen(card, id);
    }
  }
}

function handleScrollSeenEntries(entries) {
  if (scrollSeenSuppressed || !isFeedPaneVisible()) return;
  const feedPane = document.querySelector(".feed-pane");
  if (!feedPane) return;
  const curTop = feedPane.scrollTop;
  if (curTop > scrollSeenLastTop) {
    lastScrollDownAt = performance.now();
  }
  scrollSeenLastTop = curTop;

  const feedRect = feedPane.getBoundingClientRect();
  const now = performance.now();
  const scrolledDownRecently = curTop > 0 && lastScrollDownAt > 0 && now - lastScrollDownAt <= 1500;

  for (const entry of entries) {
    const card = entry.target;
    const id = card && card.dataset ? card.dataset.id : "";
    if (!id) continue;
    const rect = entry.boundingClientRect;
    if (!rect || rect.height <= 0 || rect.width <= 0) continue;

    if (entry.isIntersecting && entry.intersectionRatio >= 0.2) {
      scrollSeenVisibleIds.add(id);
      continue;
    }

    const rootTop = entry.rootBounds ? entry.rootBounds.top : feedRect.top;
    if (
      scrolledDownRecently &&
      scrollSeenVisibleIds.has(id) &&
      rect.bottom <= rootTop + 12
    ) {
      scrollSeenVisibleIds.delete(id);
      markCardAndCollapsedSiblingsScrolledSeen(card, id);
    }
  }
}

function syncScrollSeenObserver(precomputedVisible = null) {
  disconnectScrollSeenObserver();
  if (typeof IntersectionObserver === "undefined") return;
  const feedVisible = precomputedVisible === null ? isFeedPaneVisible() : Boolean(precomputedVisible);
  if (!feedVisible) return;
  const feedPane = document.querySelector(".feed-pane");
  const grid = document.getElementById("cards-grid");
  if (!feedPane || !grid) return;

  scrollSeenLastTop = feedPane.scrollTop;
  scrollSeenObserver = new IntersectionObserver(handleScrollSeenEntries, {
    root: feedPane,
    threshold: [0, 0.05, 0.2],
  });
  grid.querySelectorAll(".card[data-id]").forEach((card) => {
    scrollSeenObserver.observe(card);
  });
}

function handleResponsiveViewportChange() {
  positionFiltersPopover();
  const feedPane = document.querySelector(".feed-pane");
  scrollSeenLastTop = feedPane ? feedPane.scrollTop : 0;
  lastScrollDownAt = 0;
  if (isMobileViewport() && state.view === "split") {
    setView("list");
    return;
  }
  syncScrollSeenObserver();
}

function markViewed(id) {
  if (!id) return;
  const item = state.listingById.get(id);
  const wasAlreadyViewed = item ? isViewed(item) : state.viewed.has(id);
  let viewedChanged = false;
  if (!state.viewed.has(id)) {
    state.viewed.add(id);
    viewedChanged = true;
  }
  let urlsChanged = false;
  if (item) {
    for (const uk of getUniqueUrlKeys(item)) {
      if (!state.viewedUrls.has(uk)) {
        state.viewedUrls.add(uk);
        urlsChanged = true;
      }
    }
  }
  if (viewedChanged) saveSet(STORAGE_VIEWED, state.viewed);
  if (urlsChanged) saveSet(STORAGE_VIEWED_URLS, state.viewedUrls);
  if (item) recordViewedPrice(item);
  if (wasAlreadyViewed) return;
  const entry = markersById.get(id);
  if (entry) {
    entry.marker.options._isViewed = true;
    const isActive = state.activeId === id || (!state.activeId && state.drawerId === id);
    syncMarkerPinHtml(entry, isActive);
    const pinEl = entry.marker.getElement()?.querySelector(".sf-pin");
    if (pinEl) {
      pinEl.classList.add("is-viewed");
    }
    if (markersLayer && typeof markersLayer.refreshClusters === "function") {
      markersLayer.refreshClusters(entry.marker);
    }
  }
  const cardEl = document.querySelector(`.card[data-id="${CSS.escape(id)}"]`);
  if (cardEl) cardEl.classList.add("is-viewed");
  updateHeaderCounts();
}

function highlightListing(id, scrollCard = false) {
  if (state.activeId && state.activeId !== id && markersById.has(state.activeId)) {
    const prevEntry = markersById.get(state.activeId);
    syncMarkerPinHtml(prevEntry, false);
    const prevPin = prevEntry.marker.getElement()?.querySelector(".sf-pin");
    if (prevPin) prevPin.classList.remove("is-active");
    const prevOpts = prevEntry.marker.options || {};
    const prevTierZ = prevOpts._isTier1 ? 200 : prevOpts._tierNum === 3 ? 40 : prevOpts._tierNum === 4 ? 20 : 60;
    prevEntry.marker.setZIndexOffset(prevOpts._isSaved ? 300 : prevOpts._isViewed ? 10 : prevTierZ);
  }
  state.activeId = id;
  syncActivePin();

  if (activeCardEl && activeCardEl.dataset.id !== id) {
    activeCardEl.classList.remove("is-selected");
    activeCardEl = null;
  }
  if (id) {
    let card = activeCardEl || document.querySelector(`.card[data-id="${CSS.escape(id)}"]`);
    if (!card && scrollCard) {
      const gk = state.groupKeyByItemId.get(id);
      if (gk) {
        state.collapsedGroups.delete(gk);
        state.expandedGroups.add(gk);
        updateGroupElementInPlace(gk);
        card = document.querySelector(`.card[data-id="${CSS.escape(id)}"]`);
      }
    }
    if (card) {
      card.classList.add("is-selected");
      activeCardEl = card;
      if (scrollCard) {
        const img = card.querySelector("img[loading='lazy']");
        if (img) img.loading = "eager";
        suppressScrollSeenBriefly(prefersReducedMotion() ? 60 : 500);
        card.scrollIntoView({
          behavior: prefersReducedMotion() ? "auto" : "smooth",
          block: "center",
        });
      }
    }
  }
}

function armMapFilterSuppression(fallbackMs = 900, mode = "once") {
  suppressMapFilter = true;
  suppressMapFilterMode = mode;
  clearTimeout(suppressMapTimer);
  suppressMapTimer = setTimeout(() => {
    suppressMapFilter = false;
  }, fallbackMs);
}

function runWithSuppressedMapFilter(fn, fallbackMs = 900, mode = "once") {
  armMapFilterSuppression(fallbackMs, mode);
  try {
    fn();
  } catch (err) {
    suppressMapFilter = false;
    clearTimeout(suppressMapTimer);
    throw err;
  }
}

function focusMarker(id) {
  const entry = markersById.get(id);
  if (!entry || !map || state.view === "list") return;

  const targetLatLng = entry.marker.getLatLng();
  const curZoom = typeof map.getZoom === "function" ? map.getZoom() : DEFAULT_FOCUS_ZOOM;
  const needsZoomAdjust = curZoom < DEFAULT_FOCUS_ZOOM || curZoom > DEFAULT_FOCUS_ZOOM + 1.5;
  const targetZoom = curZoom < DEFAULT_FOCUS_ZOOM ? DEFAULT_FOCUS_ZOOM : DEFAULT_FOCUS_ZOOM + 0.5;
  const centerPt = typeof map.latLngToContainerPoint === "function" ? map.latLngToContainerPoint(map.getCenter()) : null;
  const targetPt = typeof map.latLngToContainerPoint === "function" ? map.latLngToContainerPoint(targetLatLng) : null;
  const pixelDist = centerPt && targetPt ? centerPt.distanceTo(targetPt) : Infinity;

  if (needsZoomAdjust) {
    runWithSuppressedMapFilter(() => {
      map.setView(targetLatLng, targetZoom, { animate: false });
    }, 700, "once");
  } else if (pixelDist >= 2) {
    runWithSuppressedMapFilter(() => {
      map.panTo(targetLatLng, { animate: false });
    }, 700, "once");
  }
  syncActivePin();
}

function rescueFocusFromHiddenNav() {
  const active = document.activeElement;
  if (!active || active === document.body) return;
  const navIds = ["lightbox-prev", "lightbox-next", "d-prev", "d-next", "d-expand"];
  const stranded = navIds.some((navId) => {
    const el = document.getElementById(navId);
    return el && el.classList.contains("hidden") && (active === el || el.contains(active));
  });
  if (!stranded) return;
  const fallbackId = state.lightboxOpen ? "lightbox-close" : "drawer-close";
  const fallback = document.getElementById(fallbackId);
  if (fallback && fallback.isConnected && !fallback.classList.contains("hidden") && typeof fallback.focus === "function") {
    fallback.focus({ preventScroll: true });
  }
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

  // Thumbnail in drawer: hide broken thumbnail and update drawer/lightbox counter/arrows
  if (img.classList.contains("gallery-thumb")) {
    img.classList.add("hidden");
    const failed = state.failedPhotos.get(id);
    const workingIndices = photos.map((_, i) => i).filter((i) => !failed || !failed.has(i));
    const drawerImg = document.getElementById("drawer-main-img");
    if (drawerImg && drawerImg.dataset.imgId === id) {
      const curIdx = Number(drawerImg.dataset.imgIdx);
      const pos = Math.max(0, workingIndices.indexOf(curIdx));
      const countEl = document.querySelector("#drawer-body .gallery-count");
      if (countEl) {
        if (workingIndices.length > 0) {
          countEl.textContent = `${pos + 1} / ${workingIndices.length}`;
        } else {
          countEl.classList.add("hidden");
        }
      }
      if (workingIndices.length <= 1) {
        document.querySelectorAll("#drawer-body .photo-arrow").forEach((el) => el.classList.add("hidden"));
      }
      if (workingIndices.length === 0) {
        drawerImg.closest(".gallery-main")?.querySelector("#d-expand")?.classList.add("hidden");
      }
    }
    if (state.lightboxOpen) {
      const lbImg = document.getElementById("lightbox-img");
      if (lbImg && lbImg.dataset.imgId === id) {
        if (workingIndices.length === 0) {
          closeLightbox();
        } else {
          const lbCurIdx = Number(lbImg.dataset.imgIdx);
          if (failed && failed.has(lbCurIdx)) {
            renderLightbox();
          } else {
            const lbPos = Math.max(0, workingIndices.indexOf(lbCurIdx));
            const lbCountEl = document.getElementById("lightbox-count");
            if (lbCountEl) lbCountEl.textContent = `${lbPos + 1} / ${workingIndices.length}`;
            const hasMulti = workingIndices.length > 1;
            document.getElementById("lightbox-prev")?.classList.toggle("hidden", !hasMulti);
            document.getElementById("lightbox-next")?.classList.toggle("hidden", !hasMulti);
          }
        }
      }
    }
    rescueFocusFromHiddenNav();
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
        const failedDot = card.querySelector(`.photo-dot[data-photo-idx="${failedIdx}"]`);
        if (failedDot) failedDot.remove();
        const dots = card.querySelectorAll(".photo-dot:not(.hidden)");
        const dotsWrap = card.querySelector(".photo-dots");
        if (dotsWrap) dotsWrap.classList.toggle("is-dense", dots.length > 14);
        if (dots.length <= 1) {
          card.querySelectorAll(".photo-arrow, .photo-dots").forEach((el) => el.classList.add("hidden"));
        } else {
          dots.forEach((d) => d.classList.toggle("active", Number(d.dataset.photoIdx) === nextIdx));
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
      if (workingIndices.length <= 1) {
        document.querySelectorAll("#drawer-body .photo-arrow").forEach((el) => el.classList.add("hidden"));
      }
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
        wrap.querySelectorAll(".photo-arrow, .gallery-count, #d-expand").forEach((el) => el.classList.add("hidden"));
      }
    }
    rescueFocusFromHiddenNav();
    return;
  }

  if (img.id === "lightbox-img") {
    if (nextIdx >= 0) {
      state.drawerPhotoIdx = nextIdx;
      state.photoIdx.set(id, nextIdx);
      img.dataset.imgIdx = String(nextIdx);
      img.src = photos[nextIdx];
      const failed = state.failedPhotos.get(id);
      const workingIndices = photos.map((_, i) => i).filter((i) => !failed || !failed.has(i));
      const pos = Math.max(0, workingIndices.indexOf(nextIdx));
      const countEl = document.getElementById("lightbox-count");
      if (countEl) countEl.textContent = `${pos + 1} / ${workingIndices.length}`;
      const hasMulti = workingIndices.length > 1;
      document.getElementById("lightbox-prev")?.classList.toggle("hidden", !hasMulti);
      document.getElementById("lightbox-next")?.classList.toggle("hidden", !hasMulti);
      const drawerImg = document.getElementById("drawer-main-img");
      if (drawerImg && drawerImg.dataset.imgId === id) {
        drawerImg.style.display = "block";
        drawerImg.dataset.imgIdx = String(nextIdx);
        drawerImg.src = photos[nextIdx];
        const drawerCount = document.querySelector("#drawer-body .gallery-count");
        if (drawerCount) drawerCount.textContent = `${pos + 1} / ${workingIndices.length}`;
        if (workingIndices.length <= 1) {
          document.querySelectorAll("#drawer-body .photo-arrow").forEach((el) => el.classList.add("hidden"));
        }
        document.querySelectorAll("#drawer-body .gallery-thumb").forEach((t) => {
          const ti = Number(t.dataset.thumb);
          if (failed && failed.has(ti)) t.classList.add("hidden");
          t.classList.toggle("active", ti === nextIdx);
        });
      }
    } else {
      const drawerImg = document.getElementById("drawer-main-img");
      if (drawerImg && drawerImg.dataset.imgId === id) {
        drawerImg.style.display = "none";
        const wrap = drawerImg.closest(".gallery-main");
        if (wrap) {
          const fb = wrap.querySelector(".photo-empty");
          if (fb) fb.classList.remove("hidden");
          wrap.querySelectorAll(".photo-arrow, .gallery-count, #d-expand").forEach((el) => el.classList.add("hidden"));
        }
      }
      closeLightbox();
      showToast("Photos unavailable");
    }
    rescueFocusFromHiddenNav();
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
    dots.forEach((d) => d.classList.toggle("active", Number(d.dataset.photoIdx) === next));
  }
}

function updateDrawerPhoto(nextIdx) {
  const item = state.listingById.get(state.drawerId);
  const photos = getPhotos(item);
  if (!item || !photos.length || nextIdx < 0 || nextIdx >= photos.length) return;

  state.drawerPhotoIdx = nextIdx;
  state.photoIdx.set(item.id, nextIdx);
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
    const expandBtn = wrap.querySelector("#d-expand");
    if (expandBtn) expandBtn.classList.remove("hidden");
  }

  const failed = state.failedPhotos.get(item.id);
  const workingIndices = photos.map((_, i) => i).filter((i) => !failed || !failed.has(i));
  const pos = Math.max(0, workingIndices.indexOf(nextIdx));
  const countEl = document.querySelector("#drawer-body .gallery-count");
  if (countEl) {
    countEl.textContent = `${pos + 1} / ${workingIndices.length}`;
    countEl.classList.toggle("hidden", workingIndices.length === 0);
  }
  document.querySelectorAll("#drawer-body .photo-arrow").forEach((el) => {
    el.classList.toggle("hidden", workingIndices.length <= 1);
  });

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
  if (!item || photos.length <= 1) return false;
  const failed = state.failedPhotos.get(item.id);
  const workingCount = photos.reduce((acc, _, i) => acc + (failed && failed.has(i) ? 0 : 1), 0);
  if (workingCount <= 1) return false;
  const step = delta >= 0 ? 1 : -1;
  const next = findNextWorkingPhotoIdx(item, state.drawerPhotoIdx + step, step);
  if (next >= 0 && next !== state.drawerPhotoIdx) {
    updateDrawerPhoto(next);
    return true;
  }
  return false;
}

function getDrawerNavItems() {
  if (!Array.isArray(state.groups) || state.groups.length === 0) {
    return state.filtered;
  }
  const nav = [];
  for (let i = 0; i < state.groups.length; i += 1) {
    const g = state.groups[i];
    if (!g || !Array.isArray(g.items) || g.items.length === 0) continue;
    nav.push(g.items[0]);
    if (g.items.length > 1) {
      const expanded = isGroupExpanded(g);
      const drawerInSiblings =
        Boolean(state.drawerId) && g.items.some((x, idx) => idx > 0 && x.id === state.drawerId);
      if (expanded || drawerInSiblings) {
        for (let j = 1; j < g.items.length; j += 1) {
          nav.push(g.items[j]);
        }
      }
    }
  }
  return nav;
}

function updateDrawerNav() {
  const posEl = document.getElementById("drawer-pos");
  const prevBtn = document.getElementById("drawer-prev");
  const nextBtn = document.getElementById("drawer-next");
  if (!posEl || !prevBtn || !nextBtn) return;

  const navItems = getDrawerNavItems();
  const total = navItems.length;
  const idx = state.drawerId ? navItems.findIndex((item) => item.id === state.drawerId) : -1;
  if (idx >= 0) {
    state.drawerLastIdx = idx;
    posEl.textContent = `${idx + 1} / ${total}`;
    prevBtn.disabled = total <= 1 || idx <= 0;
    nextBtn.disabled = total <= 1 || idx >= total - 1;
  } else {
    const anchor = Math.min(Math.max(state.drawerLastIdx, 0), total);
    const item = state.drawerId ? state.listingById.get(state.drawerId) : null;
    if (total === 0) {
      posEl.textContent = "";
    } else if (item && isSaved(item) && state.unseenOnly) {
      posEl.textContent = `Saved · ${total}`;
    } else {
      posEl.textContent = `• / ${total}`;
    }
    prevBtn.disabled = total === 0 || anchor <= 0;
    nextBtn.disabled = total === 0 || anchor >= total;
  }

  const drawerEl = document.getElementById("detail-drawer");
  const active = document.activeElement;
  if (
    drawerEl &&
    !drawerEl.classList.contains("hidden") &&
    active &&
    (active === prevBtn || active === nextBtn) &&
    active.disabled
  ) {
    const drawerClose = document.getElementById("drawer-close");
    if (drawerClose && typeof drawerClose.focus === "function") {
      drawerClose.focus({ preventScroll: true });
    }
  }
}

function stepDrawerListing(delta) {
  const navItems = getDrawerNavItems();
  if (!state.drawerId || !navItems.length) return;
  const idx = navItems.findIndex((item) => item.id === state.drawerId);
  if (idx < 0) {
    const anchor = Math.min(Math.max(state.drawerLastIdx, 0), navItems.length);
    const targetIdx = delta >= 0 ? anchor : anchor - 1;
    if (targetIdx < 0 || targetIdx >= navItems.length) return;
    openDrawer(navItems[targetIdx].id);
    return;
  }
  const nextIdx = idx + delta;
  if (nextIdx < 0 || nextIdx >= navItems.length) return;
  openDrawer(navItems[nextIdx].id);
}

function openDrawer(id) {
  const item = state.listingById.get(id);
  if (!item) return;
  if (state.drawerId && state.drawerId !== id) {
    flushDrawerNote();
  }
  closeFiltersPopover();
  const drawerEl = document.getElementById("detail-drawer");
  const wasClosed = !state.drawerId || (drawerEl && drawerEl.classList.contains("hidden"));
  if (wasClosed) {
    const prevActive = document.activeElement;
    lastDrawerFocusEl =
      prevActive && prevActive !== document.body && (!drawerEl || !drawerEl.contains(prevActive))
        ? prevActive
        : null;
  }
  markViewed(id);
  state.drawerId = id;
  const curIdx = getDrawerNavItems().findIndex((x) => x.id === id);
  state.drawerLastIdx = curIdx >= 0 ? curIdx : 0;
  const preferred = state.photoIdx.get(id) || 0;
  const safeIdx = findNextWorkingPhotoIdx(item, preferred, 1);
  state.drawerPhotoIdx = safeIdx >= 0 ? safeIdx : 0;
  highlightListing(id, false);
  renderDrawer();
  const drawerBody = document.getElementById("drawer-body");
  if (drawerBody) drawerBody.scrollTop = 0;
  document.getElementById("drawer-backdrop")?.classList.remove("hidden");
  if (drawerEl) drawerEl.classList.remove("hidden");
  const active = document.activeElement;
  if (
    !active ||
    active.tagName === "INPUT" ||
    active.tagName === "SELECT" ||
    active.tagName === "TEXTAREA" ||
    active.isContentEditable ||
    active.disabled ||
    (drawerEl && !drawerEl.contains(active))
  ) {
    if (active && typeof active.blur === "function") active.blur();
    const drawerClose = document.getElementById("drawer-close");
    if (drawerClose && typeof drawerClose.focus === "function") {
      drawerClose.focus({ preventScroll: true });
    }
  }
  focusMarker(id);
}

function renderDrawer() {
  const item = state.listingById.get(state.drawerId);
  if (!item) return;

  updateDrawerHeaderButtons();

  const photos = getPhotos(item);
  const failed = state.failedPhotos.get(item.id);
  const idx = findNextWorkingPhotoIdx(item, state.drawerPhotoIdx, 1);
  if (idx >= 0) state.drawerPhotoIdx = idx;

  const priceNum = Number(item.price);
  const sqftNum = Number(item.sqft);
  const ppsf =
    Number.isFinite(priceNum) && priceNum > 0 && Number.isFinite(sqftNum) && sqftNum > 0
      ? `$${(priceNum / sqftNum).toFixed(2)}/sf`
      : null;

  const hasBeds = item.beds !== null && item.beds !== undefined && item.beds !== "";
  const specs = [
    hasBeds ? `${esc(item.beds)} bd` : null,
    item.baths ? `${esc(item.baths)} ba` : null,
    Number.isFinite(sqftNum) && sqftNum > 0 ? `${sqftNum.toLocaleString()} sq ft` : null,
    item.neighborhood ? esc(item.neighborhood) : null,
    ppsf,
  ]
    .filter(Boolean)
    .join(" · ");

  const links = dedupListingLinks(item.urls);
  const linksHtml = links
    .map((u, i) =>
      `<a class="${i === 0 ? "drawer-primary-link" : "drawer-secondary-link"}" href="${esc(safeHref(u.url))}" target="_blank" rel="noopener noreferrer">Open on ${esc(u.label)} &#8599;</a>`
    )
    .join("");

  const dropAmt = Number(item.price_drop_amount);
  const hasPriceDrop = isPriceDrop(item);
  const dropBadgeHtml = hasPriceDrop
    ? `<span class="price-drop-badge">${Number.isFinite(dropAmt) && dropAmt > 0 ? `Price drop -$${dropAmt.toLocaleString()}` : "Price drop"}</span>`
    : "";

  const facts = [
    ["All-in cost", item.all_in_note],
    ["Move-in", item.move_in_date],
    ["Laundry", item.laundry],
    ["Rent control", item.rent_control],
    ["Parking", item.parking],
    ["Layout", item.wfh_fit],
  ].filter(([, v]) => v);

  const workingIndices = photos.map((_, i) => i).filter((i) => !failed || !failed.has(i));
  const workingCount = workingIndices.length;
  const workingPos = Math.max(0, workingIndices.indexOf(idx));
  const galleryHtml =
    idx >= 0
      ? `<div class="gallery-main">
           <img id="drawer-main-img" src="${esc(photos[idx])}" alt="${esc(shortAddress(item.address))}" referrerpolicy="no-referrer" decoding="async" data-img-id="${esc(item.id)}" data-img-idx="${idx}" title="Click to view full screen" />
           <div class="photo-empty hidden">Photo unavailable</div>
           <button type="button" class="gallery-expand" id="d-expand" aria-label="View full screen">Full screen</button>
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

  const factsHtml = facts.length
    ? `<div class="drawer-section"><h2>Details</h2><ul class="facts-list">${facts
        .map(([k, v]) => {
          const isVerify = /^(?:verify|check)\b/i.test(String(v).trim());
          return `<li><span class="fact-k">${esc(k)}</span><span class="fact-v">${esc(v)}${isVerify ? `<span class="fact-badge-verify">Verify</span>` : ""}</span></li>`;
        })
        .join("")}</ul></div>`
    : "";

  const watchoutsText = Array.isArray(item.watchouts)
    ? item.watchouts.map((w) => String(w ?? "").trim()).filter(Boolean).join(" · ")
    : typeof item.watchouts === "string"
      ? item.watchouts.trim()
      : "";

  const scoreNum = Number(item.score);
  const existingNote = getCommentText(item);
  const drawerBody = document.getElementById("drawer-body");
  if (!drawerBody) return;
  drawerBody.innerHTML = `
    ${galleryHtml}
    <div class="drawer-price-row">
      <span class="drawer-price-group">
        <span class="drawer-price">${fmtPrice(item.price)}/mo</span>
        ${dropBadgeHtml}
      </span>
      <span class="drawer-score">${Number.isFinite(scoreNum) ? `Match ${esc(scoreNum)}/100` : "Match --/100"}</span>
    </div>
    <h2 class="drawer-address">${esc(shortAddress(item.address) || item.title)}</h2>
    <p class="drawer-sub">${specs}</p>
    <div class="drawer-cta-row">${linksHtml}</div>
    <div class="drawer-section drawer-note-section">
      <div class="drawer-note-head">
        <label class="drawer-note-label" for="drawer-note-input">Note for Jetski</label>
        <span id="drawer-note-status" class="drawer-note-status" aria-live="polite"></span>
      </div>
      <textarea id="drawer-note-input" class="drawer-note-input" rows="2" maxlength="${MAX_COMMENT_LEN}" placeholder="Leave a note for Jetski (e.g. book tour, too small, ask about parking)...">${esc(existingNote)}</textarea>
      <div class="drawer-note-actions">
        <span class="drawer-note-hint">Auto-saves and syncs across devices</span>
        <div class="drawer-note-btns">
          <button type="button" id="drawer-note-clear" class="text-btn drawer-note-clear${existingNote ? "" : " hidden"}">Clear</button>
          <button type="button" id="drawer-note-save" class="drawer-note-save hidden">Save note</button>
        </div>
      </div>
    </div>
    ${item.why_ranked_here ? `<div class="drawer-section"><h2>Summary</h2><p>${esc(item.why_ranked_here)}</p></div>` : ""}
    ${watchoutsText ? `<div class="drawer-section"><h2>Watchout</h2><p>${esc(watchoutsText)}</p></div>` : ""}
    ${factsHtml}
    <p class="drawer-kbd-hint">Keys: ← → photos · J/K next/prev · S save · H hide</p>
  `;
}

function setDrawerNoteStatus(text, autoFade = false) {
  const el = document.getElementById("drawer-note-status");
  if (!el) return;
  clearTimeout(noteStatusTimer);
  el.textContent = text || "";
  if (autoFade && text) {
    noteStatusTimer = setTimeout(() => {
      const cur = document.getElementById("drawer-note-status");
      if (cur && cur.textContent === text) cur.textContent = "";
    }, 2400);
  }
}

function updateDrawerNoteControls() {
  if (!state.drawerId) return;
  const input = document.getElementById("drawer-note-input");
  const clearBtn = document.getElementById("drawer-note-clear");
  const saveBtn = document.getElementById("drawer-note-save");
  if (!input) return;
  const current = normalizeCommentText(input.value);
  const saved = getCommentText(state.drawerId);
  const isDirty = current !== saved;
  if (saveBtn) saveBtn.classList.toggle("hidden", !isDirty);
  if (clearBtn) clearBtn.classList.toggle("hidden", !current && !saved);
}

function syncDrawerNoteFromState() {
  if (!state.drawerId) return;
  const input = document.getElementById("drawer-note-input");
  if (!input) return;
  if (document.activeElement === input || noteSaveTimer) return;
  const saved = getCommentText(state.drawerId);
  if (input.value !== saved) {
    input.value = saved;
  }
  updateDrawerNoteControls();
}

function saveListingComment(id, rawText, { silentStatus = false } = {}) {
  if (!id) return false;
  const item = state.listingById.get(id);
  const keys = item ? getItemKeys(item) : [id];
  const clean = normalizeCommentText(rawText);
  const prev = getCommentText(item || id);
  if (clean === prev) {
    if (state.drawerId === id) updateDrawerNoteControls();
    return false;
  }
  keys.forEach((k) => delete state.comments[k]);
  if (clean) {
    state.comments[id] = { text: clean, updated_at: Date.now() };
  }
  saveComments();
  markViewed(id);
  if (state.unseenOnly && !state.savedOnly && state.drawerId === id) {
    const cardEl = document.querySelector(`.card[data-id="${CSS.escape(id)}"]`);
    if (cardEl && item) patchCardElementInPlace(cardEl, item);
    updateHeaderCounts();
  } else {
    applyFilters(false);
  }
  if (state.drawerId === id) {
    updateDrawerNoteControls();
    if (!silentStatus) {
      setDrawerNoteStatus(clean ? "Saving..." : "Clearing...");
    }
  }
  mutateSharedState("comment", id, clean, keys);
  return true;
}

function flushDrawerNote() {
  const targetId = noteSaveTargetId || state.drawerId;
  clearTimeout(noteSaveTimer);
  noteSaveTimer = null;
  noteSaveTargetId = null;
  if (!targetId) return false;
  const input = document.getElementById("drawer-note-input");
  if (!input || state.drawerId !== targetId) return false;
  return saveListingComment(targetId, input.value);
}

function updateDrawerHeaderButtons() {
  const item = state.listingById.get(state.drawerId);
  if (!item) return;
  const itemSaved = isSaved(item);
  const itemHidden = isHidden(item);
  const starBtn = document.getElementById("drawer-star");
  if (starBtn) {
    starBtn.textContent = itemSaved ? "Saved" : "Save";
    starBtn.setAttribute("aria-pressed", String(itemSaved));
  }
  const hideBtn = document.getElementById("drawer-hide");
  if (hideBtn) hideBtn.textContent = itemHidden ? "Restore" : "Hide";
  updateDrawerNav();
}

function renderLightbox() {
  const item = state.listingById.get(state.drawerId);
  const lb = document.getElementById("lightbox");
  if (!item || !lb) return;
  const photos = getPhotos(item);
  const failed = state.failedPhotos.get(item.id);
  const workingIndices = photos.map((_, i) => i).filter((i) => !failed || !failed.has(i));
  const idx = findNextWorkingPhotoIdx(item, state.drawerPhotoIdx, 1);
  if (idx < 0) {
    closeLightbox();
    return;
  }
  state.drawerPhotoIdx = idx;
  const img = document.getElementById("lightbox-img");
  if (!img) return;
  if (img.dataset.imgId !== item.id) {
    img._triedIdx = new Set();
  }
  img.classList.remove("is-zoomed");
  const stage = lb.querySelector(".lightbox-stage");
  if (stage) {
    stage.scrollTop = 0;
    stage.scrollLeft = 0;
  }
  img.dataset.imgId = item.id;
  img.dataset.imgIdx = String(idx);
  img.src = photos[idx];
  img.alt = shortAddress(item.address) || item.title || "";
  const pos = Math.max(0, workingIndices.indexOf(idx));
  const captionEl = document.getElementById("lightbox-caption");
  if (captionEl) captionEl.textContent = `${fmtPrice(item.price)} · ${shortAddress(item.address) || item.title}`;
  const countEl = document.getElementById("lightbox-count");
  if (countEl) countEl.textContent = `${pos + 1} / ${workingIndices.length}`;
  const hasMulti = workingIndices.length > 1;
  document.getElementById("lightbox-prev")?.classList.toggle("hidden", !hasMulti);
  document.getElementById("lightbox-next")?.classList.toggle("hidden", !hasMulti);
}

function openLightbox() {
  if (!state.drawerId) return;
  const lightboxEl = document.getElementById("lightbox");
  if (!lightboxEl) return;
  if (!state.lightboxOpen) {
    const prevActive = document.activeElement;
    lastLightboxFocusEl =
      prevActive && prevActive !== document.body && !lightboxEl.contains(prevActive)
        ? prevActive
        : document.getElementById("d-expand");
  }
  state.lightboxOpen = true;
  renderLightbox();
  lightboxEl.classList.remove("hidden");
  const active = document.activeElement;
  if (
    active &&
    (active.tagName === "INPUT" ||
      active.tagName === "SELECT" ||
      active.tagName === "TEXTAREA" ||
      active.isContentEditable ||
      !lightboxEl.contains(active))
  ) {
    if (typeof active.blur === "function") active.blur();
  }
  const lightboxClose = document.getElementById("lightbox-close");
  if (lightboxClose && typeof lightboxClose.focus === "function") {
    lightboxClose.focus({ preventScroll: true });
  }
}

function closeLightbox(restoreFocus = true) {
  const wasOpen = state.lightboxOpen;
  state.lightboxOpen = false;
  const lb = document.getElementById("lightbox");
  if (lb) lb.classList.add("hidden");
  const img = document.getElementById("lightbox-img");
  if (img) {
    img.classList.remove("is-zoomed");
    img._triedIdx = new Set();
  }
  const target = lastLightboxFocusEl;
  lastLightboxFocusEl = null;
  if (restoreFocus && wasOpen) {
    const isTargetUsable =
      target &&
      target.isConnected &&
      !target.disabled &&
      target.getAttribute("aria-hidden") !== "true" &&
      getComputedStyle(target).display !== "none" &&
      getComputedStyle(target).visibility !== "hidden" &&
      target.getClientRects().length > 0;
    const fallback = document.getElementById("drawer-close");
    const focusTarget = isTargetUsable ? target : fallback;
    if (focusTarget && focusTarget.isConnected && typeof focusTarget.focus === "function") {
      focusTarget.focus({ preventScroll: true });
    }
  }
}

function closeDrawer() {
  flushDrawerNote();
  closeLightbox(false);
  state.drawerId = null;
  state.drawerLastIdx = -1;
  document.getElementById("drawer-backdrop")?.classList.add("hidden");
  document.getElementById("detail-drawer")?.classList.add("hidden");
  highlightListing(null, false);
  const target = lastDrawerFocusEl;
  lastDrawerFocusEl = null;
  if (target && target.isConnected && typeof target.focus === "function") {
    target.focus({ preventScroll: true });
  }
}

function positionFiltersPopover() {
  const popover = document.getElementById("filters-popover");
  if (!popover || popover.classList.contains("hidden")) return;
  popover.style.left = "";
  popover.style.right = "";
  popover.style.top = "";
  popover.style.maxHeight = "";
  const anchor = popover.parentElement;
  if (window.innerWidth <= 860) {
    const headerEl = document.querySelector(".header");
    const headerRect = headerEl ? headerEl.getBoundingClientRect() : null;
    const anchorRect = anchor ? anchor.getBoundingClientRect() : null;
    const bottomEdge = Math.max(headerRect ? headerRect.bottom : 0, anchorRect ? anchorRect.bottom : 0);
    const top = Math.max(60, Math.round(bottomEdge + 6));
    popover.style.top = `${top}px`;
    popover.style.maxHeight = `calc(100dvh - ${top + 16}px)`;
    return;
  }
  if (!anchor) return;
  const anchorRect = anchor.getBoundingClientRect();
  const rect = popover.getBoundingClientRect();
  const popWidth = rect.width || 304;
  const pad = 8;
  let desiredLeft = anchorRect.right - popWidth;
  if (desiredLeft < pad) {
    desiredLeft = Math.min(anchorRect.left, window.innerWidth - popWidth - pad);
  }
  desiredLeft = Math.max(pad, Math.min(desiredLeft, window.innerWidth - popWidth - pad));
  if (Math.abs(desiredLeft - (anchorRect.right - popWidth)) > 0.5) {
    popover.style.left = `${desiredLeft - anchorRect.left}px`;
    popover.style.right = "auto";
  }
}

function closeFiltersPopover() {
  const popover = document.getElementById("filters-popover");
  const filtersBtn = document.getElementById("filters-btn");
  if (popover && !popover.classList.contains("hidden")) {
    const hadFocusInside = popover.contains(document.activeElement);
    popover.classList.add("hidden");
    popover.style.left = "";
    popover.style.right = "";
    popover.style.top = "";
    popover.style.maxHeight = "";
    if (filtersBtn) {
      filtersBtn.setAttribute("aria-expanded", "false");
      if (hadFocusInside) filtersBtn.focus();
    }
    return true;
  }
  return false;
}

function toggleSave(id) {
  const item = state.listingById.get(id);
  const keys = item ? getItemKeys(item) : [id];
  const willAdd = item ? !isSaved(item) : !state.saved.has(id);
  if (willAdd) {
    state.saved.add(id);
    if (item) recordViewedPrice(item);
    keys.forEach((k) => state.hidden.delete(k));
    saveSet(STORAGE_HIDDEN, state.hidden);
    showToast("Saved for both of you");
  } else {
    keys.forEach((k) => state.saved.delete(k));
    showToast("Removed from saved");
  }
  saveSet(STORAGE_SAVED, state.saved);
  applyFilters(false);
  if (state.drawerId === id) updateDrawerHeaderButtons();
  mutateSharedState("saved", id, willAdd, keys);
}

function toggleHide(id, keepDrawerOpen = false) {
  const item = state.listingById.get(id);
  const keys = item ? getItemKeys(item) : [id];
  const willHide = item ? !isHidden(item) : !state.hidden.has(id);
  const closingDrawer = Boolean(willHide && state.drawerId === id && !keepDrawerOpen);
  const drawerIdx = closingDrawer ? state.filtered.findIndex((x) => x.id === id) : -1;
  if (willHide) {
    state.hidden.add(id);
    keys.forEach((k) => state.saved.delete(k));
    saveSet(STORAGE_SAVED, state.saved);
    showToast("Hidden for both of you");
    if (closingDrawer) closeDrawer();
  } else {
    keys.forEach((k) => state.hidden.delete(k));
    showToast("Restored apartment");
  }
  saveSet(STORAGE_HIDDEN, state.hidden);
  applyFilters(false);
  if (closingDrawer && !state.flags.has("show_dismissed")) {
    const drawerEl = document.getElementById("detail-drawer");
    const active = document.activeElement;
    if (
      !active ||
      active === document.body ||
      !active.isConnected ||
      (drawerEl && drawerEl.contains(active)) ||
      active.closest(".hidden")
    ) {
      let focused = false;
      if (state.view !== "map") {
        const grid = document.getElementById("cards-grid");
        const cards = grid ? grid.querySelectorAll(".card") : [];
        if (cards.length > 0) {
          const targetIdx = Math.min(Math.max(drawerIdx >= 0 ? drawerIdx : 0, 0), cards.length - 1);
          const focusEl = cards[targetIdx].querySelector('button[data-action="save"], button[data-action="hide"], a[href]');
          if (focusEl && typeof focusEl.focus === "function") {
            focusEl.focus({ preventScroll: true });
            focused = document.activeElement === focusEl;
          }
        }
      }
      if (!focused) {
        const fallback = document.getElementById("search-input");
        if (fallback && typeof fallback.focus === "function") {
          fallback.focus({ preventScroll: true });
        }
      }
    }
  }
  if (state.drawerId === id) updateDrawerHeaderButtons();
  mutateSharedState("hidden", id, willHide, keys);
}

function setView(view) {
  if (view === "split" && isMobileViewport()) {
    view = "list";
  }
  const prevView = state.view;
  if (prevView !== "map" && view === "map") {
    const feedPane = document.querySelector(".feed-pane");
    if (feedPane) savedFeedScrollTop = feedPane.scrollTop;
    disconnectScrollSeenObserver();
  }
  if (view === "list") {
    captureValidMapBounds();
  }
  state.view = view;
  const ws = document.getElementById("workspace");
  if (ws) {
    ws.classList.remove("view-split", "view-list", "view-map");
    ws.classList.add(`view-${view}`);
  }
  document.querySelectorAll("#view-toggle .seg-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === view);
  });
  if (prevView === "map" && view !== "map") {
    const targetScrollTop = savedFeedScrollTop;
    scrollSeenSuppressed = true;
    lastScrollDownAt = 0;
    disconnectScrollSeenObserver();
    requestAnimationFrame(() => {
      const feedPane = document.querySelector(".feed-pane");
      if (feedPane && state.view !== "map") {
        feedPane.scrollTop = targetScrollTop;
        scrollSeenLastTop = feedPane.scrollTop;
      }
      scrollSeenSuppressed = false;
      syncScrollSeenObserver();
    });
  } else if (view !== "map") {
    lastScrollDownAt = 0;
    syncScrollSeenObserver();
  }
  if (map && view !== "list") {
    setTimeout(() => {
      syncMapViewportSize();
    }, 100);
  }
}

function clearScanOnlyFilters() {
  state.newOnly = false;
  state.unseenOnly = false;
  document.getElementById("new-only-btn")?.setAttribute("aria-pressed", "false");
  document.getElementById("unseen-only-btn")?.setAttribute("aria-pressed", "false");
  applyFilters(false);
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
  state.unseenOnly = false;
  state.savedOnly = false;
  state.flags.clear();
  state.filterByMap = false;
  state.expandedGroups.clear();
  state.collapsedGroups.clear();

  const setVal = (id, val) => {
    const el = document.getElementById(id);
    if (el) el.value = val;
  };
  setVal("search-input", "");
  setVal("price-select", "5500");
  setVal("tier-select", "all");
  setVal("neighborhood-select", "all");
  setVal("source-select", "all");
  setVal("sort-select", "score");
  const mapBoundsCb = document.getElementById("map-bounds-checkbox");
  if (mapBoundsCb) mapBoundsCb.checked = false;
  document.getElementById("new-only-btn")?.setAttribute("aria-pressed", "false");
  document.getElementById("unseen-only-btn")?.setAttribute("aria-pressed", "false");
  document.getElementById("starred-btn")?.setAttribute("aria-pressed", "false");
  document.querySelectorAll("#beds-filter .seg-item").forEach((b) => b.classList.toggle("active", b.dataset.beds === "all"));
  document.querySelectorAll('#filters-popover input[type="checkbox"]').forEach((c) => { c.checked = false; });

  applyFilters(true);
}

async function copyTextToClipboard(text) {
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to execCommand textarea fallback
    }
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-9999px";
    ta.style.left = "-9999px";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    const prevFocus = document.activeElement;
    ta.focus();
    ta.select();
    ta.setSelectionRange(0, text.length);
    const ok = typeof document.execCommand === "function" && document.execCommand("copy");
    ta.remove();
    if (prevFocus && prevFocus.isConnected && typeof prevFocus.focus === "function") {
      prevFocus.focus({ preventScroll: true });
    }
    return Boolean(ok);
  } catch {
    return false;
  }
}

function bindEvents() {
  document.getElementById("search-input")?.addEventListener("input", (e) => {
    state.search = e.target.value;
    state.collapsedGroups.clear();
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => applyFilters(false), 80);
  });

  document.getElementById("price-select")?.addEventListener("change", (e) => {
    state.maxPrice = Number(e.target.value);
    applyFilters(false);
  });

  document.getElementById("beds-filter")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".seg-item");
    if (!btn) return;
    state.beds = btn.dataset.beds;
    document.querySelectorAll("#beds-filter .seg-item").forEach((b) => b.classList.toggle("active", b === btn));
    applyFilters(false);
  });

  document.getElementById("view-toggle")?.addEventListener("click", (e) => {
    const btn = e.target.closest(".seg-item");
    if (!btn) return;
    setView(btn.dataset.view);
  });

  // Filters popover
  const filtersBtn = document.getElementById("filters-btn");
  const popover = document.getElementById("filters-popover");
  if (filtersBtn && popover) {
    filtersBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      const open = popover.classList.toggle("hidden") === false;
      filtersBtn.setAttribute("aria-expanded", String(open));
      if (open) positionFiltersPopover();
      else {
        popover.style.left = "";
        popover.style.right = "";
        popover.style.top = "";
        popover.style.maxHeight = "";
      }
    });
    document.getElementById("close-filters-btn")?.addEventListener("click", closeFiltersPopover);
    document.addEventListener("click", (e) => {
      if (!popover.classList.contains("hidden") && !popover.contains(e.target) && e.target !== filtersBtn) {
        closeFiltersPopover();
      }
    });
    const mapContainer = document.getElementById("map");
    if (mapContainer) {
      mapContainer.addEventListener(
        "pointerdown",
        (e) => {
          if (!popover.classList.contains("hidden") && !popover.contains(e.target) && e.target !== filtersBtn) {
            closeFiltersPopover();
          }
        },
        true
      );
    }
    popover.addEventListener("change", (e) => {
      const cb = e.target.closest('input[data-filter]');
      if (!cb) return;
      if (cb.checked) state.flags.add(cb.dataset.filter);
      else state.flags.delete(cb.dataset.filter);
      applyFilters(false);
    });
  }

  document.getElementById("tier-select")?.addEventListener("change", (e) => {
    state.tier = e.target.value;
    applyFilters(false);
  });
  document.getElementById("neighborhood-select")?.addEventListener("change", (e) => {
    state.neighborhood = e.target.value;
    applyFilters(false);
  });
  document.getElementById("source-select")?.addEventListener("change", (e) => {
    state.source = e.target.value;
    applyFilters(false);
  });
  document.getElementById("sort-select")?.addEventListener("change", (e) => {
    state.sort = e.target.value;
    applyFilters(false);
  });

  document.getElementById("new-only-btn")?.addEventListener("click", () => {
    if (state.savedOnly) {
      state.savedOnly = false;
      state.newOnly = true;
      state.unseenOnly = false;
    } else {
      state.newOnly = !state.newOnly;
    }
    document.getElementById("starred-btn")?.setAttribute("aria-pressed", "false");
    document.getElementById("new-only-btn")?.setAttribute("aria-pressed", String(state.newOnly));
    applyFilters(true);
  });

  document.getElementById("unseen-only-btn")?.addEventListener("click", () => {
    if (state.savedOnly) {
      state.savedOnly = false;
      state.unseenOnly = true;
      state.newOnly = false;
    } else {
      state.unseenOnly = !state.unseenOnly;
    }
    document.getElementById("starred-btn")?.setAttribute("aria-pressed", "false");
    document.getElementById("unseen-only-btn")?.setAttribute("aria-pressed", String(state.unseenOnly));
    applyFilters(true);
  });

  document.getElementById("starred-btn")?.addEventListener("click", () => {
    state.savedOnly = !state.savedOnly;
    if (state.savedOnly) {
      state.newOnly = false;
      state.unseenOnly = false;
    }
    document.getElementById("starred-btn")?.setAttribute("aria-pressed", String(state.savedOnly));
    applyFilters(false);
  });

  document.getElementById("reset-filters-btn")?.addEventListener("click", resetFilters);
  const emptyResetBtn = document.getElementById("empty-reset-btn");
  if (emptyResetBtn) {
    emptyResetBtn.addEventListener("click", () => {
      if (emptyResetBtn.dataset.mode === "clear-scan-filters") {
        clearScanOnlyFilters();
      } else {
        resetFilters();
      }
    });
  }

  document.getElementById("map-bounds-checkbox")?.addEventListener("change", (e) => {
    state.filterByMap = e.target.checked;
    applyFilters(false);
  });
  document.getElementById("fit-bounds-btn")?.addEventListener("click", () => {
    state.filterByMap = false;
    const mapBoundsCb = document.getElementById("map-bounds-checkbox");
    if (mapBoundsCb) mapBoundsCb.checked = false;
    applyFilters(true);
  });

  document.getElementById("copy-starred-btn")?.addEventListener("click", async () => {
    const items = state.listings
      .filter((l) => isSaved(l) && !isHidden(l))
      .sort((a, b) => {
        const sd = (Number(b.score) || 0) - (Number(a.score) || 0);
        return sd !== 0 ? sd : (Number(a.price) || 99999) - (Number(b.price) || 99999);
      });
    if (!items.length) return;
    const text = items
      .map((l) => {
        const label = shortAddress(l.address) || l.title || "SF Listing";
        const hood = String(l.neighborhood || "").trim();
        const meta = hood ? `${fmtPrice(l.price)}, ${hood}` : fmtPrice(l.price);
        const candidates = dedupListingLinks(l.urls).map((u) => safeHref(u.url));
        if (l.url) candidates.push(safeHref(l.url));
        const link = candidates.find((href) => href && href !== "#") || "";
        return link ? `${label} (${meta}) - ${link}` : `${label} (${meta})`;
      })
      .join("\n");
    const copied = await copyTextToClipboard(text);
    if (copied) {
      showToast(`Copied ${items.length} saved link${items.length === 1 ? "" : "s"}`);
    } else {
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
  const lightboxEl = document.getElementById("lightbox");
  grid?.addEventListener("error", onImgError, true);
  drawerBody?.addEventListener("error", onImgError, true);
  mapEl?.addEventListener("error", onImgError, true);
  lightboxEl?.addEventListener("error", onImgError, true);

  // Card clicks & hover sync
  if (grid) {
    grid.addEventListener("click", (e) => {
      const stopEl = e.target.closest("[data-stop]");
      if (stopEl) {
        const stopCard = stopEl.closest(".card[data-id]");
        if (stopCard) markViewed(stopCard.dataset.id);
        return;
      }
      const btn = e.target.closest("[data-action]");
      if (btn) {
        e.stopPropagation();
        const { action, id, groupKey } = btn.dataset;
        if (action === "toggle-group") {
          toggleGroup(groupKey);
        } else if (action === "prev") {
          markViewed(id);
          stepCardPhoto(id, -1);
        } else if (action === "next") {
          markViewed(id);
          stepCardPhoto(id, 1);
        } else if (action === "save") {
          markViewed(id);
          toggleSave(id);
        } else if (action === "hide") {
          markViewed(id);
          toggleHide(id);
        }
        return;
      }
      const card = e.target.closest(".card[data-id]");
      if (card) openDrawer(card.dataset.id);
    });

    grid.addEventListener("keydown", (e) => {
      if (e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
      if (e.key !== "Enter" && e.key !== " ") return;
      const target = e.target;
      if (!target || typeof target.closest !== "function") return;
      if (target.closest("button, a, input, select, textarea, [data-stop], [data-action]")) return;
      const card = target.closest(".card[data-id]");
      if (card && target === card) {
        e.preventDefault();
        openDrawer(card.dataset.id);
      }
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

    grid.addEventListener("pointerleave", () => {
      if (state.drawerId) {
        highlightListing(state.drawerId, false);
      } else if (state.activeId) {
        highlightListing(null, false);
      }
    });
  }

  // Map popup -> open drawer
  mapEl?.addEventListener("click", (e) => {
    if (e.target.closest("a")) return;
    const trigger = e.target.closest("[data-open-drawer]");
    if (trigger) openDrawer(trigger.dataset.openDrawer);
  });

  // Drawer interactions
  document.getElementById("drawer-close")?.addEventListener("click", closeDrawer);
  document.getElementById("drawer-prev")?.addEventListener("click", () => stepDrawerListing(-1));
  document.getElementById("drawer-next")?.addEventListener("click", () => stepDrawerListing(1));
  document.getElementById("drawer-backdrop")?.addEventListener("click", closeDrawer);
  document.getElementById("drawer-star")?.addEventListener("click", () => {
    if (state.drawerId) toggleSave(state.drawerId);
  });
  document.getElementById("drawer-hide")?.addEventListener("click", () => {
    if (state.drawerId) toggleHide(state.drawerId);
  });
  drawerBody?.addEventListener("click", (e) => {
    const target = e.target;
    if (!target || typeof target.closest !== "function") return;
    if (target.closest("#d-prev")) {
      stepDrawerPhoto(-1);
    } else if (target.closest("#d-next")) {
      stepDrawerPhoto(1);
    } else if (target.closest("#drawer-main-img") || target.closest("#d-expand")) {
      openLightbox();
    } else if (target.closest("#drawer-note-save")) {
      flushDrawerNote();
    } else if (target.closest("#drawer-note-clear")) {
      clearTimeout(noteSaveTimer);
      noteSaveTimer = null;
      noteSaveTargetId = null;
      const input = document.getElementById("drawer-note-input");
      if (input) input.value = "";
      if (state.drawerId) {
        const changed = saveListingComment(state.drawerId, "");
        if (!changed) {
          updateDrawerNoteControls();
          setDrawerNoteStatus("");
        }
      }
    } else {
      const thumb = target.closest("[data-thumb]");
      if (thumb && drawerBody.contains(thumb)) {
        updateDrawerPhoto(Number(thumb.dataset.thumb));
      }
    }
  });

  drawerBody?.addEventListener("input", (e) => {
    const input = e.target && e.target.id === "drawer-note-input" ? e.target : null;
    if (!input || !state.drawerId) return;
    updateDrawerNoteControls();
    const targetId = state.drawerId;
    noteSaveTargetId = targetId;
    clearTimeout(noteSaveTimer);
    noteSaveTimer = setTimeout(() => {
      noteSaveTimer = null;
      noteSaveTargetId = null;
      if (state.drawerId !== targetId) return;
      const curInput = document.getElementById("drawer-note-input");
      if (curInput) saveListingComment(targetId, curInput.value);
    }, 650);
  });

  drawerBody?.addEventListener("focusout", (e) => {
    if (e.target && e.target.id === "drawer-note-input") {
      const nextId = e.relatedTarget && e.relatedTarget.id;
      if (nextId === "drawer-note-clear" || nextId === "drawer-note-save") return;
      flushDrawerNote();
    }
  });

  drawerBody?.addEventListener("keydown", (e) => {
    if (e.target && e.target.id === "drawer-note-input" && (e.metaKey || e.ctrlKey) && e.key === "Enter") {
      e.preventDefault();
      flushDrawerNote();
    }
  });

  // Fullscreen lightbox interactions
  document.getElementById("lightbox-close")?.addEventListener("click", () => closeLightbox());
  document.getElementById("lightbox-prev")?.addEventListener("click", (e) => {
    e.stopPropagation();
    if (stepDrawerPhoto(-1)) renderLightbox();
  });
  document.getElementById("lightbox-next")?.addEventListener("click", (e) => {
    e.stopPropagation();
    if (stepDrawerPhoto(1)) renderLightbox();
  });
  document.getElementById("lightbox-img")?.addEventListener("click", (e) => {
    e.stopPropagation();
    e.target.classList.toggle("is-zoomed");
  });
  lightboxEl?.addEventListener("click", (e) => {
    if (e.target.id === "lightbox" || e.target.classList.contains("lightbox-stage")) {
      closeLightbox();
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (state.lightboxOpen) {
        closeLightbox();
        return;
      }
      if (closeFiltersPopover()) {
        return;
      }
      if (state.drawerId) {
        closeDrawer();
      }
      return;
    }
    if (e.key === "Tab" && !e.ctrlKey && !e.metaKey && !e.altKey) {
      const modalEl = state.lightboxOpen
        ? document.getElementById("lightbox")
        : state.drawerId
          ? document.getElementById("detail-drawer")
          : null;
      if (modalEl && !modalEl.classList.contains("hidden")) {
        const focusables = Array.from(
          modalEl.querySelectorAll(
            'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
          )
        ).filter((el) => {
          if (el.disabled || el.getAttribute("aria-hidden") === "true") return false;
          const cs = getComputedStyle(el);
          return cs.display !== "none" && cs.visibility !== "hidden" && el.getClientRects().length > 0;
        });
        if (focusables.length === 0) {
          e.preventDefault();
          return;
        }
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        const active = document.activeElement;
        if (e.shiftKey) {
          if (!modalEl.contains(active) || active.disabled || active === first) {
            e.preventDefault();
            last.focus({ preventScroll: true });
          }
        } else if (!modalEl.contains(active) || active.disabled || active === last) {
          e.preventDefault();
          first.focus({ preventScroll: true });
        }
      }
      return;
    }
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const active = document.activeElement;
    if (
      active &&
      (active.tagName === "INPUT" ||
        active.tagName === "SELECT" ||
        active.tagName === "TEXTAREA" ||
        active.isContentEditable)
    ) {
      return;
    }
    if (!state.lightboxOpen && isMapVisible()) {
      if (e.key === "+" || e.key === "=") {
        e.preventDefault();
        map.zoomIn(map.options.zoomDelta || 0.5, { animate: false });
        return;
      }
      if (e.key === "-" || e.key === "_") {
        e.preventDefault();
        map.zoomOut(map.options.zoomDelta || 0.5, { animate: false });
        return;
      }
    }
    if (!state.drawerId) return;
    if (e.key === "ArrowLeft") {
      e.preventDefault();
      if (stepDrawerPhoto(-1) && state.lightboxOpen) renderLightbox();
      return;
    }
    if (e.key === "ArrowRight") {
      e.preventDefault();
      if (stepDrawerPhoto(1) && state.lightboxOpen) renderLightbox();
      return;
    }
    if (state.lightboxOpen) return;
    const k = e.key.toLowerCase();
    if (k === "j" || e.key === "ArrowDown") {
      e.preventDefault();
      stepDrawerListing(1);
    } else if (k === "k" || e.key === "ArrowUp") {
      e.preventDefault();
      stepDrawerListing(-1);
    } else if (k === "s") {
      e.preventDefault();
      toggleSave(state.drawerId);
    } else if (k === "h") {
      e.preventDefault();
      const prevId = state.drawerId;
      const prevFiltered = state.filtered.slice();
      const idx = prevFiltered.findIndex((item) => item.id === prevId);
      const savedAnchor = state.drawerLastIdx;
      toggleHide(prevId, true);
      const stillVisible = state.filtered.some((item) => item.id === prevId);
      if (!stillVisible) {
        let nextId = null;
        if (idx >= 0) {
          const remainingIds = new Set(state.filtered.map((item) => item.id));
          for (let i = idx + 1; i < prevFiltered.length; i += 1) {
            if (remainingIds.has(prevFiltered[i].id)) {
              nextId = prevFiltered[i].id;
              break;
            }
          }
          if (!nextId) {
            for (let i = idx - 1; i >= 0; i -= 1) {
              if (remainingIds.has(prevFiltered[i].id)) {
                nextId = prevFiltered[i].id;
                break;
              }
            }
          }
        } else if (state.filtered.length > 0) {
          const targetIdx = Math.min(Math.max(savedAnchor, 0), state.filtered.length - 1);
          nextId = state.filtered[targetIdx].id;
        }
        if (nextId && state.listingById.has(nextId)) {
          openDrawer(nextId);
        } else {
          closeDrawer();
        }
      } else if (state.drawerId === prevId) {
        updateDrawerHeaderButtons();
      }
    }
  });

  window.addEventListener("resize", handleResponsiveViewportChange);
  const feedPaneEl = document.querySelector(".feed-pane");
  if (feedPaneEl) {
    feedPaneEl.addEventListener(
      "scroll",
      () => {
        const curTop = feedPaneEl.scrollTop;
        if (scrollSeenSuppressed) {
          scrollSeenLastTop = curTop;
          return;
        }
        if (curTop > scrollSeenLastTop) {
          lastScrollDownAt = performance.now();
          if (!scrollSeenRaf) {
            scrollSeenRaf = requestAnimationFrame(() => {
              scrollSeenRaf = 0;
              markScrolledPastCardsInFeed();
            });
          }
        } else if (curTop < scrollSeenLastTop) {
          lastScrollDownAt = 0;
        }
        scrollSeenLastTop = curTop;
      },
      { passive: true }
    );
  }
  window.addEventListener("focus", () => pullSharedState(false));
  window.addEventListener("online", () => {
    const lbImg = document.getElementById("lightbox-img");
    if (lbImg) lbImg._triedIdx = new Set();
    if (state.failedPhotos.size > 0) {
      state.failedPhotos.clear();
      if (state.listings.length > 0) {
        const scroller = document.querySelector(".feed-pane");
        const prevTop = scroller ? scroller.scrollTop : 0;
        renderCards(true);
        if (scroller && prevTop > 0) scroller.scrollTop = prevTop;
        if (state.drawerId) {
          flushDrawerNote();
          renderDrawer();
          if (state.lightboxOpen) {
            if (lbImg && lbImg.complete && lbImg.naturalWidth === 0) {
              lbImg.removeAttribute("src");
            }
            renderLightbox();
          }
        }
      }
    }
    pullSharedState(false);
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      flushDrawerNote();
    } else {
      pullSharedState(false);
    }
  });
  window.addEventListener("pagehide", () => {
    flushDrawerNote();
  });
  setInterval(() => {
    if (!document.hidden) pullSharedState(false);
  }, 20000);
}

function applySeenBaselineData(data) {
  try {
    if (!data || typeof data !== "object" || Array.isArray(data)) return;
    const ver = typeof data.version === "string" ? data.version.trim() : "";
    if (!ver) return;
    let appliedVer = "";
    try {
      appliedVer = localStorage.getItem(STORAGE_SEEN_BASELINE) || "";
    } catch {}
    if (appliedVer === ver) return;

    let viewedChanged = false;
    if (Array.isArray(data.ids)) {
      for (const rawId of data.ids) {
        const id = typeof rawId === "string" ? rawId.trim() : "";
        if (id && !state.viewed.has(id)) {
          state.viewed.add(id);
          viewedChanged = true;
        }
      }
    }
    let pricesChanged = false;
    if (data.prices && typeof data.prices === "object" && !Array.isArray(data.prices)) {
      for (const [rawK, rawP] of Object.entries(data.prices)) {
        const k = typeof rawK === "string" ? rawK.trim() : "";
        const p = Number(rawP);
        if (k && Number.isFinite(p) && p > 0 && state.viewedPrices[k] !== p) {
          state.viewedPrices[k] = p;
          pricesChanged = true;
        }
      }
    }
    if (viewedChanged) saveSet(STORAGE_VIEWED, state.viewed);
    if (pricesChanged) saveViewedPrices();
    safeLocalStorageSet(STORAGE_SEEN_BASELINE, ver);
  } catch {
    // Optional baseline file: ignore cleanly if malformed
  }
}

async function fetchSeenBaselineJson(cacheBust) {
  try {
    const res = await fetchWithTimeout(`data/seen_baseline.json?t=${cacheBust}`, { cache: "no-store" }, 5000);
    if (!res.ok) return null;
    return await res.json();
  } catch {
    return null;
  }
}

async function boot() {
  setView(isMobileViewport() ? "list" : "split");
  initMap();
  bindEvents();

  try {
    const cacheBust = Date.now();
    const [res, baselineData] = await Promise.all([
      fetchWithTimeout(`data/listings.json?t=${cacheBust}`, {}, 10000),
      fetchSeenBaselineJson(cacheBust),
    ]);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const payload = await res.json();
    state.meta = payload;
    state.evictedDelistedIds = new Set(
      Array.isArray(payload.evicted_delisted_ids)
        ? payload.evicted_delisted_ids.filter((x) => typeof x === "string" && x.trim()).map((x) => x.trim())
        : []
    );
    state.listingById.clear();
    state.listings = (payload.listings || []).map((item, i) => {
      const canonicalId = String(item.dedup_key || item.id || `listing_${i}`).trim() || `listing_${i}`;
      const legacy = Array.isArray(item.legacy_ids) ? [...item.legacy_ids] : [];
      const rawIdStr = item.id !== null && item.id !== undefined ? String(item.id).trim() : "";
      if (rawIdStr && rawIdStr !== canonicalId && !legacy.includes(rawIdStr)) {
        legacy.push(rawIdStr);
      }
      const normalized = {
        ...item,
        id: canonicalId,
        legacy_ids: legacy,
      };
      state.listingById.set(normalized.id, normalized);
      return normalized;
    });
    rebuildUniqueUrlKeysIndex();
    applySeenBaselineData(baselineData);
    reconcileViewedAliases();
    seedLegacyViewedPrices();
    populateFilterOptions();
    applyFilters(true);
    pullSharedState(true);
  } catch (err) {
    const summaryEl = document.getElementById("result-summary");
    if (summaryEl) summaryEl.textContent = "Could not load listings";
    const gridEl = document.getElementById("cards-grid");
    if (gridEl) {
      gridEl.innerHTML = `<div class="empty-state"><p class="empty-title">${esc(err.message)}</p></div>`;
    }
  }
}

boot();
